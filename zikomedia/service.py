"""Wiring of ZIKO Media: store + backend + ingestion + web server + cleanup loop.

zikomedia.main creates one FilesService for the whole process (master and all child bots share it;
each bot only ever gets a TenantFiles bound to its own tenant_id).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zikomedia.backend import LocalBackend
from zikomedia.config import FilesConfig, load_or_create_secret
from zikomedia.ingest import Ingestor
from zikomedia.migrations import MASTER_SCOPE
from zikomedia.store import FileStore, TenantFiles

logger = logging.getLogger("zikomedia")
MASTER_TENANT = 0


@dataclass
class PlatformHooks:
    """Master-only operations the dashboard may call (provided by zikomedia.main)."""
    list_bots: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None
    set_bot_enabled: Callable[[int, bool], Awaitable[None]] | None = None


class FilesService:
    def __init__(self, config: FilesConfig, *, store: FileStore | None = None,
                 backend: LocalBackend | None = None, admin_ids: Iterable[int] = ()) -> None:
        self.config = config
        self.admin_ids = frozenset(admin_ids)
        self.store = store or FileStore(
            config.db_path, max_file_mb=config.max_file_mb, default_expiry_days=config.default_expiry_days,
            max_expiry_days=config.max_expiry_days, quota_mb=config.tenant_quota_mb)
        self.backend = backend or LocalBackend(config.storage_dir)
        self.ingestor = Ingestor(self.backend)
        self.hooks = PlatformHooks()
        self._runner: Any = None
        self._cleanup_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ construction
    @classmethod
    def from_env(cls, environ: Mapping[str, str], *, data_dir: Path,
                 admin_ids: Iterable[int]) -> FilesService | None:
        config = FilesConfig.from_env(environ, data_dir=data_dir)
        if not config.enabled:
            return None
        config = config.with_secret(load_or_create_secret(data_dir / "files-secret.key"))
        return cls(config, admin_ids=admin_ids)

    async def initialize(self) -> None:
        self.backend.initialize()
        await self.store.initialize()

    async def start(self) -> None:
        """Initializes storage, starts the HTTP server and the cleanup loop."""
        from aiohttp import web

        from zikomedia.web import create_app

        await self.initialize()
        app = create_app(self)
        self._runner = web.AppRunner(app, access_log=None, handle_signals=False, shutdown_timeout=5)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.config.bind_host, self.config.bind_port,
                           reuse_address=True)
        await site.start()
        logger.info("Files server listening on %s:%s public_url=%s",
                    self.config.bind_host, self.config.bind_port, self.config.public_url)
        self._cleanup_task = asyncio.create_task(self.cleanup_loop(), name="ziko-media-cleanup")

    async def close(self) -> None:
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            await asyncio.gather(self._cleanup_task, return_exceptions=True)
        if self._runner is not None:
            await self._runner.cleanup()
        await self.store.close()

    # ------------------------------------------------------------------ helpers
    def for_tenant(self, tenant_id: int) -> TenantFiles:
        return self.store.for_tenant(tenant_id)

    def link_url(self, token: str) -> str:
        return f"{self.config.public_url}/d/{token}"

    async def issue_login_url(self, *, user_id: int, tenant_id: int) -> str:
        """One-time dashboard login link. Platform admins on the master bot get the master scope."""
        scope = MASTER_SCOPE if tenant_id == MASTER_TENANT and user_id in self.admin_ids else tenant_id
        token = await self.store.issue_login_token(user_id=user_id, scope=scope)
        return f"{self.config.public_url}/panel/login?t={token}"

    async def delete_files(self, files: TenantFiles, file_ids: Iterable[int], *, actor: str) -> None:
        """Deletes files of ONE tenant and removes blobs nothing refers to any more."""
        await self.release_blobs(await files.delete_files(list(file_ids), actor=actor))

    async def release_blobs(self, released: Iterable[tuple[int, str]]) -> int:
        released = list(released)
        if not released:
            return 0
        keys = dict(released)
        async with self.ingestor.blob_lock:
            removed = await self.store.forget_blobs(keys)
            for blob_id in removed:
                try:
                    await asyncio.to_thread(self.backend.delete, keys[blob_id])
                except Exception as exc:
                    logger.warning("Blob removal failed blob_id=%s error=%s", blob_id, type(exc).__name__)
        return len(removed)

    # ------------------------------------------------------------------ cleanup
    async def cleanup_once(self) -> dict[str, int]:
        expired = await self.store.expire_due()
        removed = await self.release_blobs(expired)
        # Blobs released by deletions that were interrupted before their backend removal.
        removed += await self.release_blobs(await self.store.orphan_blobs())
        leftovers = await asyncio.to_thread(self.backend.sweep_incoming)
        await self.store.prune()
        result = {"expired_blobs": len(expired), "removed_blobs": removed, "partial_uploads": leftovers}
        if any(result.values()):
            logger.info("Files cleanup %s", result)
        return result

    async def cleanup_loop(self) -> None:
        while True:
            try:
                await self.cleanup_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Files cleanup failed")
            await asyncio.sleep(self.config.cleanup_seconds)

    # ------------------------------------------------------------------ bot integration
    def create_router(self, *, tenant_id: int, owner_ids: frozenset[int]) -> Any:
        from zikomedia.bot import create_files_router
        return create_files_router(lambda: self, tenant_id=tenant_id, owner_ids=owner_ids)


class FilesController:
    """Owns the running FilesService and restarts it when the Telegram panel changes settings.

    Routers of the master and child bots are always installed and ask ``current()`` on every
    update, so switching the feature on, off or to new settings needs no process restart.
    """

    def __init__(self, *, settings: Any, registry: Any, manager: Any,
                 environ: Mapping[str, str] | None = None) -> None:
        import os

        self.settings = settings
        self.registry = registry
        self.manager = manager
        self.environ = dict(os.environ if environ is None else environ)
        self.data_dir = settings.database_path.parent
        self.admin_ids = frozenset(settings.admin_ids)
        self._service: FilesService | None = None
        self.last_error: str | None = None
        self._lock = asyncio.Lock()

    def current(self) -> FilesService | None:
        return self._service

    def values(self) -> dict[str, str]:
        from zikomedia import runtime_config
        return runtime_config.merged(self.environ, self.data_dir)

    def preview(self) -> tuple[FilesConfig | None, str | None]:
        """The configuration that would be applied now, or the validation error."""
        from zikomedia.config import FilesConfigError
        try:
            return FilesConfig.from_env(self.values(), data_dir=self.data_dir), None
        except FilesConfigError as exc:
            return None, str(exc)

    async def update(self, **changes: str) -> tuple[bool, str | None]:
        """Saves panel values (keys as in runtime_config.PANEL_KEYS) and applies them."""
        from zikomedia import runtime_config
        stored = runtime_config.load(self.data_dir)
        stored.update({k: str(v) for k, v in changes.items()})
        await asyncio.to_thread(runtime_config.save, self.data_dir, stored)
        return await self.apply()

    async def apply(self) -> tuple[bool, str | None]:
        """(running, error). Stops the current service and starts one with the latest values."""
        from zikomedia.config import FilesConfigError
        async with self._lock:
            old, self._service = self._service, None
            if old is not None:
                await old.close()
            self.last_error = None
            try:
                service = FilesService.from_env(self.values(), data_dir=self.data_dir,
                                                admin_ids=self.admin_ids)
            except FilesConfigError as exc:
                self.last_error = str(exc)
                logger.critical("ZIKO Media is disabled: %s", exc)
                return False, self.last_error
            if service is None:
                return False, None
            self._install_hooks(service)
            try:
                await service.start()
            except OSError as exc:
                self.last_error = f"HTTP server could not start on {service.config.bind_host}:" \
                                  f"{service.config.bind_port} ({type(exc).__name__})"
                logger.critical("ZIKO Media: %s", self.last_error)
                await service.close()
                return False, self.last_error
            self._service = service
            return True, None

    def _install_hooks(self, service: FilesService) -> None:
        registry, manager = self.registry, self.manager

        async def list_bots() -> list[dict[str, Any]]:
            return [{"bot_id": t.bot_id, "username": t.username, "user_id": t.user_id,
                     "enabled": t.enabled, "runtime": manager.runtime_state(t.bot_id)}
                    for t in await registry.list_tenants()]

        async def set_bot_enabled(bot_id: int, enabled: bool) -> None:
            await registry.set_tenant_enabled(bot_id, enabled)
            if enabled:
                await manager.restart_tenant(bot_id)
            else:
                await manager.stop_tenant(bot_id)

        service.hooks.list_bots = list_bots
        service.hooks.set_bot_enabled = set_bot_enabled

    async def close(self) -> None:
        async with self._lock:
            if self._service is not None:
                await self._service.close()
                self._service = None

    def create_router(self, *, tenant_id: int, owner_ids: frozenset[int]) -> Any:
        from zikomedia.bot import create_files_router
        return create_files_router(self.current, tenant_id=tenant_id, owner_ids=owner_ids)

    def create_setup_router(self) -> Any:
        from zikomedia.setup_panel import create_setup_router
        return create_setup_router(self)


async def start_files(*, settings: Any, registry: Any, manager: Any,
                      environ: Mapping[str, str] | None = None) -> FilesController:
    """Creates the controller for zikomedia.main and starts the service if it is enabled.

    Never raises for configuration problems: auto-reply must keep running. The error is kept
    in ``last_error`` and shown in the master bot's files panel.
    """
    controller = FilesController(settings=settings, registry=registry, manager=manager, environ=environ)
    await controller.apply()
    manager.files = controller
    return controller
