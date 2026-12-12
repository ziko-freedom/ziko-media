"""Wiring of ZIKO Media: store + backend + ingestion + web server + cleanup loop.

zikomedia.main creates one FilesService for the whole process (master and all child bots share it;
each bot only ever gets a TenantFiles bound to its own tenant_id).
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from zikomedia.backend import LocalBackend, StorageBackend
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
    notify_admins: Callable[[str], Awaitable[None]] | None = None
    # (tenant_id, text) -> the bot's owner for tenant_id > 0, or every platform admin for 0.
    notify_tenant: Callable[[int, str], Awaitable[None]] | None = None


class FilesService:
    def __init__(self, config: FilesConfig, *, store: FileStore | None = None,
                 backend: StorageBackend | None = None, admin_ids: Iterable[int] = ()) -> None:
        self.config = config
        self.admin_ids = frozenset(admin_ids)
        # Per-user key store written by 1.7.0 (read-only here). Absent on every install before
        # 1.7.0 -> None. A half-present or unsafe key store is logged loudly but does not stop the
        # platform: plain files keep working, and every encrypted item then fails with a clear
        # error instead of being served as ciphertext.
        self.keystore: Any = None
        self.keystore_error: str | None = None
        if store is None or backend is None:
            from zikomedia.keystore import KeyStore, KeyStoreError
            try:
                self.keystore = KeyStore.open(config.keys_dir)
            except (KeyStoreError, OSError) as exc:
                self.keystore_error = str(exc)
                logger.critical("Key store unusable (%s); encrypted files and names cannot be read", exc)
        self.store = store or FileStore(
            config.db_path, max_file_mb=config.max_file_mb, default_expiry_days=config.default_expiry_days,
            max_expiry_days=config.max_expiry_days, quota_mb=config.tenant_quota_mb, keystore=self.keystore)
        # `or None`: a config built directly (not via from_env) may have encrypt_blobs=True but an
        # empty blob_key -- passing b"" would make AESGCM raise on the first upload. The key is
        # always passed for READING when one exists (from_env loads an existing key file even
        # with encryption off), so turning ZM_ENCRYPT_BLOBS off never strands encrypted blobs.
        blob_key = config.blob_key or None
        self.backend = backend or LocalBackend(
            config.storage_dir,
            encryption_key=blob_key if config.encrypt_blobs else None, read_key=blob_key,
            keystore=self.keystore)
        self.ingestor = Ingestor(self.backend)
        self.hooks = PlatformHooks()
        self.usernames: dict[int, str] = {}  # tenant_id -> bot username (for t.me delivery links)
        self._last_optimize: Any = None
        self._last_disk_alert: float | None = None  # None: never alerted
        self._last_backup_alert: float | None = None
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
        blob_key_file = data_dir / "blobs-secret.key"
        if config.encrypt_blobs or blob_key_file.is_file():
            # Created only when encryption is on; an existing one is always loaded, so blobs
            # encrypted while it was on stay readable after it is switched off again.
            config = config.with_blob_key(load_or_create_secret(blob_key_file))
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

    def telegram_url(self, tenant_id: int, token: str) -> str | None:
        username = self.usernames.get(tenant_id)
        return f"https://t.me/{username}?start={token}" if username else None

    async def issue_login_url(self, *, user_id: int, tenant_id: int) -> str:
        """One-time dashboard login link. Platform admins on the master bot get the master scope.

        The token travels in the URL FRAGMENT (``#t=...``), never the query string: a fragment
        is never sent to the server, so it cannot land in this server's access log, a reverse
        proxy's log, or a Referer header the way ``?t=...`` could."""
        scope = MASTER_SCOPE if tenant_id == MASTER_TENANT and user_id in self.admin_ids else tenant_id
        token = await self.store.issue_login_token(user_id=user_id, scope=scope)
        return f"{self.config.public_url}/panel/login#t={token}"

    async def delete_files(self, files: TenantFiles, file_ids: Iterable[int], *, actor: str) -> None:
        """Deletes files of ONE tenant and removes blobs nothing refers to any more."""
        await self.release_blobs(await files.delete_files(list(file_ids), actor=actor))

    async def purge_tenant(self, tenant_id: int) -> None:
        """Deletes ALL data and stored files of one child bot. Irreversible; call only once the
        bot is fully disconnected, so nothing can still be writing to it."""
        blobs = await self.store.purge_tenant(tenant_id)
        for _blob_id, key in blobs:
            try:
                await asyncio.to_thread(self.backend.delete, key)
            except Exception as exc:
                logger.warning("Blob removal during purge failed tenant=%s error=%s",
                               tenant_id, type(exc).__name__)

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
        bot_api_swept = await asyncio.to_thread(self._sweep_bot_api_cache)
        if self._optimize_due():
            await self.store.optimize()
        await self.store.prune()
        await self._check_disk_alert()
        await self._check_backup_alert()
        await self._notify_expiring_files()
        result = {"expired_blobs": len(expired), "removed_blobs": removed, "partial_uploads": leftovers,
                  "bot_api_cache_files": bot_api_swept}
        if any(result.values()):
            logger.info("Files cleanup %s", result)
        return result

    DISK_ALERT_MB = 1024  # alert well before LocalBackend's own 256 MB hard stop
    DISK_ALERT_COOLDOWN_SECONDS = 3600  # do not re-alert every cleanup cycle while still low

    async def _check_disk_alert(self) -> None:
        hook = self.hooks.notify_admins
        if hook is None:
            return
        try:
            _used, free = await asyncio.to_thread(self.backend.disk_usage)
        except Exception:
            return
        free_mb = free // (1024 * 1024)
        now = time.monotonic()
        if free_mb < self.DISK_ALERT_MB:
            if self._last_disk_alert is None or now - self._last_disk_alert >= self.DISK_ALERT_COOLDOWN_SECONDS:
                self._last_disk_alert = now
                try:
                    await hook(f"⚠️ فضای آزاد دیسک سرویس کم است "
                              f"({free_mb:,} MB). بهزودی فضا باز کنید یا دیسک را بزرگ کنید.")
                except Exception:
                    logger.warning("Disk-space admin alert failed", exc_info=True)
        else:
            self._last_disk_alert = None  # back above the threshold: the next dip alerts again

    BACKUP_STALE_HOURS = 36  # daily timer + slack; older than this = stale (1.6.5-c2)
    BACKUP_ALERT_COOLDOWN_SECONDS = 24 * 3600

    async def _check_backup_alert(self) -> None:
        """Alerts admins when the last backup failed or the last VERIFIED one is too old.
        Reads <data dir>/backup-status.json, written by `ziko-media backup` (zikomedia/backups.py);
        absent (no backup run since 1.6.5) = nothing to judge yet, no alert. Never raises."""
        hook = self.hooks.notify_admins
        if hook is None:
            return
        import json
        try:
            raw = await asyncio.to_thread(
                (self.config.db_path.parent / "backup-status.json").read_text, encoding="utf-8")
            status = json.loads(raw)
        except (OSError, ValueError):
            return
        if not isinstance(status, dict):
            return
        problem = None
        if status.get("state") == "failed":
            problem = f"آخرین بکاپ ناموفق بود (مرحله: {status.get('stage') or '?'})."
        else:
            last_ok = status.get("last_ok_at")
            try:
                age = (datetime.now(UTC) - datetime.strptime(str(last_ok), "%Y-%m-%dT%H:%M:%SZ")
                       .replace(tzinfo=UTC)).total_seconds() / 3600 if last_ok else None
            except ValueError:
                age = None
            if age is None or age > self.BACKUP_STALE_HOURS:
                problem = (f"آخرین بکاپ سالم {int(age)} ساعت پیش بوده است." if age is not None
                           else "هنوز هیچ بکاپ سالمی ثبت نشده است.")
        now = time.monotonic()
        if problem is None:
            self._last_backup_alert = None
            return
        if self._last_backup_alert is not None and now - self._last_backup_alert < self.BACKUP_ALERT_COOLDOWN_SECONDS:
            return
        self._last_backup_alert = now
        try:
            await hook(f"⚠️ {problem} روی سرور بررسی کنید: sudo ziko-media status")
        except Exception:
            logger.warning("Backup admin alert failed", exc_info=True)

    EXPIRY_WARNING_HOURS = 24  # how far ahead of a file's own expiry its owner gets pushed a warning

    async def _notify_expiring_files(self) -> None:
        """Pushes one grouped warning per tenant for files expiring within EXPIRY_WARNING_HOURS,
        instead of the owner only finding out by opening the web panel's "نزدیک انقضا" page.

        Each file is warned about at most once (store.py::mark_expiry_notice_sent) -- renewing a
        file's expiry (store.py::set_file_expiry) resets that, so it can warn again later.
        """
        hook = self.hooks.notify_tenant
        if hook is None:
            return
        try:
            grouped = await self.store.files_expiring_soon(within_hours=self.EXPIRY_WARNING_HOURS)
        except Exception:
            logger.warning("Expiry-warning lookup failed", exc_info=True)
            return
        for tenant_id, files in grouped.items():
            lines = [f"⏳ {len(files)} فایل در {self.EXPIRY_WARNING_HOURS} ساعت آینده منقضی میشوند:", ""]
            for _file_id, name, expires_at in files[:10]:
                lines.append(f"• {name} — {expires_at[:16].replace('T', ' ')} UTC")
            if len(files) > 10:
                lines.append(f"… و {len(files) - 10} فایل دیگر")
            try:
                await hook(tenant_id, "\n".join(lines))
            except Exception:
                logger.info("Expiry warning delivery failed tenant_id=%s", tenant_id, exc_info=True)
            await self.store.mark_expiry_notice_sent([f[0] for f in files])

    _BOT_API_CACHE_MAX_AGE_HOURS = 72

    def _sweep_bot_api_cache(self) -> int:
        """The local Bot API server keeps a permanent copy of every file it has served; without
        this, that directory grows without bound. Telegram re-fetches a file for the bot on
        demand, so files here are a cache, not the only copy, and are safe to age out."""
        directory = self.config.bot_api_files
        if not self.config.bot_api_url or directory is None or not directory.is_dir():
            return 0
        cutoff = time.time() - self._BOT_API_CACHE_MAX_AGE_HOURS * 3600
        removed = 0
        for path in directory.rglob("*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    _optimize_interval = timedelta(hours=6)

    def _optimize_due(self) -> bool:
        now = datetime.now(UTC)
        if self._last_optimize is None or now - self._last_optimize >= self._optimize_interval:
            self._last_optimize = now
            return True
        return False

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
        self.usernames: dict[int, str] = {}  # shared with every service instance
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
            service.usernames = self.usernames
            try:
                await service.start()
            except OSError as exc:
                self.last_error = f"HTTP server could not start on {service.config.bind_host}:" \
                                  f"{service.config.bind_port} ({type(exc).__name__})"
                logger.critical("ZIKO Media: %s", self.last_error)
                await service.close()
                return False, self.last_error
            except BaseException:
                # L-02 (1.6.5): any other start failure (a database error, cancellation, ...)
                # used to leave the half-started service -- its database connections and HTTP
                # runner -- behind. Close it, then let the error propagate exactly as before.
                try:
                    await service.close()
                except Exception:
                    logger.exception("Closing a service that failed to start also failed")
                raise
            self._service = service
            return True, None

    def _install_hooks(self, service: FilesService) -> None:
        registry, manager = self.registry, self.manager

        async def list_bots() -> list[dict[str, Any]]:
            return [{"bot_id": t.bot_id, "username": t.username, "user_id": t.user_id,
                     "enabled": t.enabled, "runtime": manager.runtime_state(t.bot_id)}
                    for t in await registry.list_tenants()]

        async def set_bot_enabled(bot_id: int, enabled: bool) -> None:
            # This hook is only reachable from the platform-admin web panel (do_bot_toggle checks
            # session.is_master), so it always carries the admin lock with it.
            await registry.set_tenant_enabled(bot_id, enabled, by_admin=True)
            if enabled:
                await manager.restart_tenant(bot_id)
            else:
                await manager.stop_tenant(bot_id)

        async def notify_admins(text: str) -> None:
            bot = manager.master_bot
            if bot is None:
                return
            for admin_id in self.admin_ids:
                try:
                    await bot.send_message(chat_id=admin_id, text=text)
                except Exception:
                    logger.info("Admin alert delivery failed admin_id=%s", admin_id, exc_info=True)

        async def notify_tenant(tenant_id: int, text: str) -> None:
            bot = manager.master_bot
            if bot is None:
                return
            if tenant_id == 0:
                recipients = list(self.admin_ids)
            else:
                record = await registry.get(tenant_id)
                # The bot may have been disconnected between the warning being queued and sent;
                # that is not an error, just nobody left to tell.
                recipients = [record.user_id] if record is not None else []
            for chat_id in recipients:
                try:
                    await bot.send_message(chat_id=chat_id, text=text)
                except Exception:
                    logger.info("Tenant alert delivery failed tenant_id=%s chat_id=%s",
                               tenant_id, chat_id, exc_info=True)

        service.hooks.list_bots = list_bots
        service.hooks.set_bot_enabled = set_bot_enabled
        service.hooks.notify_admins = notify_admins
        service.hooks.notify_tenant = notify_tenant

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
