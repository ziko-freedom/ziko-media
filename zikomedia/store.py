"""Metadata store for ZIKO Media (files.sqlite3).

Tenant isolation: every per-tenant operation goes through :class:`TenantFiles`, which is bound to
one tenant_id and puts it into every query. Identifiers coming from a panel or a callback are
always looked up together with that tenant_id, so an ID of another tenant behaves exactly like
an ID that does not exist. Only :meth:`FileStore.resolve_link` works across tenants, because a
link token is itself the capability (it is stored only as a SHA-256 hash).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import secrets
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from zikomedia.migrations import LATEST, MASTER_SCOPE, MIGRATIONS

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
LINK_TOKEN_BYTES = 24  # 192 bits, 32 URL-safe characters
SESSION_HOURS = 8
LOGIN_TOKEN_MINUTES = 10
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32, "maxmem": 64 * 1024 * 1024}  # legacy, read-only
_SCRYPT_V2 = {"n": 2**15, "r": 8, "p": 1, "dklen": 32, "maxmem": 64 * 1024 * 1024}  # current cost; n can
# rise later without invalidating existing hashes, since n is stored in each hash, not assumed from
# code. maxmem must stay comfortably above 128*n*r bytes (OpenSSL's own default is right at that
# edge for n=2**15 and rejects it).


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(TIME_FORMAT)


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, TIME_FORMAT).replace(tzinfo=UTC)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    """Current format: "scrypt2$n$r$p$salt$hash", self-describing so the cost can be raised later
    without a migration and without breaking passwords hashed under the previous cost."""
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, **_SCRYPT_V2)
    params = "$".join(str(_SCRYPT_V2[k]) for k in ("n", "r", "p"))
    return f"scrypt2${params}$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        if parts[0] == "scrypt2" and len(parts) == 6:
            _scheme, n, r, p, salt_b64, digest_b64 = parts
            params = {"n": int(n), "r": int(r), "p": int(p), "dklen": 32, "maxmem": 64 * 1024 * 1024}
        elif parts[0] == "scrypt" and len(parts) == 3:
            _scheme, salt_b64, digest_b64 = parts  # pre-existing hash: verified with the old cost
            params = _SCRYPT
        else:
            return False
        expected = base64.b64decode(digest_b64)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt_b64), **params)
    except (ValueError, TypeError, OverflowError, MemoryError):
        return False
    return hmac.compare_digest(expected, actual)


class FilesStoreError(RuntimeError):
    pass


class NotFound(FilesStoreError):
    pass


@dataclass(frozen=True, slots=True)
class TenantSettings:
    tenant_id: int
    enabled: bool
    suspended: bool
    upload_policy: str
    max_file_mb: int  # owner cap per upload; 0 = unlimited (up to Telegram's own limit)
    default_expiry_days: int
    quota_mb: int  # server storage per bot; 0 = unlimited
    brand_name: str
    delete_original: bool
    custom_max_file_mb: int | None
    custom_default_expiry_days: int | None
    custom_quota_mb: int | None
    protect_content: bool = False
    autodelete_seconds: int = 0
    web_limit_mb: int = 20  # files above this are kept in Telegram only (no web download);
                            # 0 = every file is kept in Telegram only, no file ever gets a web link
    per_user_quota_mb: int = 0  # 0 = unlimited; caps a non-owner uploader in "everyone" bots


@dataclass(frozen=True, slots=True)
class FileRecord:
    id: int
    tenant_id: int
    uploader_id: int
    blob_id: int
    name: str
    mime: str
    kind: str
    size: int
    created_at: str
    expires_at: str | None
    deleted_at: str | None
    downloads: int
    bytes_served: int
    sha256: str = ""
    storage_key: str = ""
    tg_file_id: str | None = None
    storage: str = "local"  # local | telegram
    auto_named: bool = False  # True: name was made up by us, not sent by the user

    @property
    def web_downloadable(self) -> bool:
        return self.storage == "local" and bool(self.storage_key)


@dataclass(frozen=True, slots=True)
class LinkRecord:
    id: int
    tenant_id: int
    file_id: int
    expires_at: str | None
    max_downloads: int | None
    downloads: int
    revoked_at: str | None
    created_by: int
    created_at: str
    has_password: bool


@dataclass(frozen=True, slots=True)
class LinkView:
    """A resolved download link; ``state`` is ok or the reason it cannot be used."""
    state: str  # ok | not_found | revoked | expired | exhausted | deleted | suspended
    link: LinkRecord | None = None
    file: FileRecord | None = None
    password_hash: str | None = None
    brand_name: str = ""
    items: tuple[FileRecord, ...] = ()  # every usable file of the link (one, or several for a bundle)
    telegram_only: bool = False  # forced join or a file above the web limit: deliver in Telegram


@dataclass(frozen=True, slots=True)
class Session:
    user_id: int
    scope: int
    csrf: str
    expires_at: str

    @property
    def is_master(self) -> bool:
        return self.scope == MASTER_SCOPE


def _file(row: Any) -> FileRecord:
    keys = row.keys()
    return FileRecord(
        id=row["id"], tenant_id=row["tenant_id"], uploader_id=row["uploader_id"],
        blob_id=row["blob_id"], name=row["name"], mime=row["mime"], kind=row["kind"],
        size=row["size"], created_at=row["created_at"], expires_at=row["expires_at"],
        deleted_at=row["deleted_at"], downloads=row["downloads"], bytes_served=row["bytes_served"],
        sha256=row["sha256"] if "sha256" in keys else "",
        storage_key=row["storage_key"] if "storage_key" in keys else "",
        tg_file_id=row["tg_file_id"] if "tg_file_id" in keys else None,
        storage=row["storage"] if "storage" in keys else "local",
        auto_named=bool(row["auto_named"]) if "auto_named" in keys else False,
    )


def _link(row: Any) -> LinkRecord:
    return LinkRecord(
        id=row["id"], tenant_id=row["tenant_id"], file_id=row["file_id"],
        expires_at=row["expires_at"], max_downloads=row["max_downloads"],
        downloads=row["downloads"], revoked_at=row["revoked_at"], created_by=row["created_by"],
        created_at=row["created_at"], has_password=row["password_hash"] is not None,
    )


_FILE_COLUMNS = (
    "f.id, f.tenant_id, f.uploader_id, f.blob_id, f.name, f.mime, f.kind, f.size, f.created_at, "
    "f.expires_at, f.deleted_at, f.downloads, f.bytes_served, f.tg_file_id, f.storage, "
    "COALESCE(b.sha256, '') AS sha256, COALESCE(b.storage_key, '') AS storage_key, f.auto_named"
)
# A file is usable when it is not deleted and its bytes exist (blob on disk, or kept in Telegram).
_FILE_USABLE = "f.deleted_at IS NULL AND (b.id IS NOT NULL OR f.storage = 'telegram')"
# Deleted files may outlive their blob row, hence the LEFT JOIN (tenant checked on both sides).
_FILE_FROM = "files f LEFT JOIN blobs b ON b.id = f.blob_id AND b.tenant_id = f.tenant_id"
_LINK_COLUMNS = (
    "l.id, l.tenant_id, l.file_id, l.expires_at, l.max_downloads, l.downloads, l.revoked_at, "
    "l.created_by, l.created_at, l.password_hash"
)
KINDS = ("document", "video", "audio", "voice", "animation", "video_note", "photo", "sticker")


class FileStore:
    def __init__(
        self, path: Path, *, max_file_mb: int = 20, default_expiry_days: int = 30,
        max_expiry_days: int = 365, quota_mb: int = 2048,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.path = Path(path)
        self.defaults = {"max_file_mb": max_file_mb, "default_expiry_days": default_expiry_days,
                         "quota_mb": quota_mb}
        self.max_expiry_days = max_expiry_days
        self.clock = clock or (lambda: datetime.now(UTC))
        self._conn: aiosqlite.Connection | None = None
        self._read_conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ lifecycle
    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        conn = await aiosqlite.connect(str(self.path), isolation_level=None)
        os.chmod(self.path, 0o600)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        # NORMAL is the recommended, still-durable setting once WAL is on (SQLite docs): a commit
        # survives an application crash; only a whole-OS crash could lose the last few commits.
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA busy_timeout=5000")
        self._conn = conn
        await self.migrate()
        # A second, read-only connection: in WAL mode it never queues behind the writer's lock,
        # so a long read (an export, a dashboard query) cannot stall uploads and downloads.
        read_conn = await aiosqlite.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None)
        read_conn.row_factory = aiosqlite.Row
        await read_conn.execute("PRAGMA busy_timeout=5000")
        self._read_conn = read_conn

    async def migrate(self) -> int:
        conn = self._require()
        async with conn.execute("PRAGMA user_version") as cur:
            current = int((await cur.fetchone())[0])
        if current > LATEST:
            raise FilesStoreError(
                f"files.sqlite3 schema v{current} is newer than this release (v{LATEST})")
        if 0 < current < LATEST:
            await self._snapshot_before_migration(current)
        for version, sql in MIGRATIONS:
            if version <= current:
                continue
            try:
                await conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={version};\nCOMMIT;")
            except BaseException:
                try:
                    await conn.execute("ROLLBACK")
                except Exception:
                    logging.getLogger("zikomedia.store").warning("ROLLBACK after a failed migration failed")
                raise
            current = version
        return current

    async def _snapshot_before_migration(self, current_version: int) -> None:
        """Best-effort safety copy of the database file before an upgrade changes its schema.

        Never blocks or fails the migration itself: a backup that cannot be written is only a
        reason to fix backups, not a reason to refuse starting the service.
        """
        import sqlite3
        target = self.path.with_name(f"{self.path.name}.pre-v{current_version}-upgrade.bak")
        if target.exists():
            return  # an earlier attempt at this same upgrade already made one

        def copy() -> None:
            src = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=30)
            try:
                dst = sqlite3.connect(str(target))
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            os.chmod(target, 0o600)
        try:
            await asyncio.to_thread(copy)
            logging.getLogger("zikomedia.store").info("Pre-migration snapshot written: %s", target)
        except Exception:
            logging.getLogger("zikomedia.store").warning(
                "Could not write a pre-migration snapshot (continuing with the migration)", exc_info=True)

    async def schema_version(self) -> int:
        async with self._require().execute("PRAGMA user_version") as cur:
            return int((await cur.fetchone())[0])

    async def close(self) -> None:
        if self._read_conn is not None:
            await self._read_conn.close()
            self._read_conn = None
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise FilesStoreError("files store is not initialized")
        return self._conn

    def now(self) -> str:
        return iso(self.clock())

    def for_tenant(self, tenant_id: int) -> TenantFiles:
        if not isinstance(tenant_id, int) or isinstance(tenant_id, bool) or tenant_id < 0:
            raise ValueError("tenant_id must be a non-negative integer")
        return TenantFiles(self, tenant_id)

    def _reader(self) -> aiosqlite.Connection:
        """The read-only connection once it exists, else the main one (e.g. during migrate())."""
        return self._read_conn if self._read_conn is not None else self._require()

    async def _fetchone(self, sql: str, params: Sequence[Any] = ()) -> Any:
        async with self._reader().execute(sql, tuple(params)) as cur:
            return await cur.fetchone()

    async def _fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[Any]:
        async with self._reader().execute(sql, tuple(params)) as cur:
            return list(await cur.fetchall())

    async def _tx(self, work: Callable[[aiosqlite.Connection], Any]) -> Any:
        conn = self._require()
        async with self._lock:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                result = await work(conn)
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
            await conn.execute("COMMIT")
            return result

    async def optimize(self) -> None:
        """Lets SQLite refresh its query-planner statistics (cheap; recommended periodically)."""
        await self._require().execute("PRAGMA optimize")

    # ------------------------------------------------------------------ public links
    async def resolve_link(self, token: str) -> LinkView:
        row = await self._fetchone(
            f"SELECT {_LINK_COLUMNS}, COALESCE(s.suspended, 0) AS suspended, "
            "COALESCE(s.enabled, 1) AS t_enabled, COALESCE(s.brand_name, '') AS brand_name, "
            "(SELECT COUNT(*) FROM required_channels c WHERE c.tenant_id = l.tenant_id) AS channels "
            "FROM links l LEFT JOIN tenant_settings s ON s.tenant_id = l.tenant_id WHERE l.token_hash = ?",
            (token_hash(token),),
        )
        if row is None:
            return LinkView("not_found")
        link = _link(row)
        records = await self.link_files(link)
        if not records:
            return LinkView("not_found")
        return self._judge(link, records, row)

    async def link_files(self, link: LinkRecord) -> list[FileRecord]:
        """Files of a link in order (bundle positions, or the single file). Same tenant only."""
        ids = [int(r["file_id"]) for r in await self._fetchall(
            "SELECT file_id FROM link_files WHERE link_id = ? AND tenant_id = ? ORDER BY position",
            (link.id, link.tenant_id))] or [link.file_id]
        marks = ",".join("?" * len(ids))
        rows = await self._fetchall(
            f"SELECT {_FILE_COLUMNS} FROM {_FILE_FROM} WHERE f.tenant_id = ? AND f.id IN ({marks})",
            (link.tenant_id, *ids))
        by_id = {int(r["id"]): _file(r) for r in rows}
        return [by_id[i] for i in ids if i in by_id]

    def _judge(self, link: LinkRecord, records: list[FileRecord], row: Any) -> LinkView:
        now = self.now()
        alive = [f for f in records if not f.deleted_at]
        fresh = [f for f in alive if not (f.expires_at and f.expires_at <= now)]
        usable = tuple(f for f in fresh if f.web_downloadable or f.storage == "telegram")
        common = {"link": link, "file": (usable or alive or records)[0], "password_hash": row["password_hash"],
                  "brand_name": row["brand_name"], "items": usable,
                  "telegram_only": bool(row["channels"]) or any(f.storage == "telegram" for f in usable)}
        if row["suspended"] or not row["t_enabled"]:
            return LinkView("suspended", **common)
        if not alive:
            return LinkView("deleted", **common)
        if link.revoked_at:
            return LinkView("revoked", **common)
        if (link.expires_at and link.expires_at <= now) or not fresh:
            return LinkView("expired", **common)
        if not usable:
            return LinkView("deleted", **common)
        if link.max_downloads is not None and link.downloads >= link.max_downloads:
            return LinkView("exhausted", **common)
        return LinkView("ok", **common)

    async def start_download(self, link_id: int, *, file_id: int | None = None) -> bool:
        """Atomically counts one download; False when the limit was reached meanwhile.

        ``file_id`` is the item actually being charged for this download attempt. It defaults
        to the link's own (nominal/first) file, but a bundle link must pass the ITEM being
        fetched — otherwise every item's download count would land on the bundle's first file.
        """
        async def work(conn: aiosqlite.Connection) -> bool:
            async with conn.execute(
                "UPDATE links SET downloads = downloads + 1 WHERE id = ? AND revoked_at IS NULL "
                "AND (max_downloads IS NULL OR downloads < max_downloads)", (link_id,),
            ) as cur:
                if cur.rowcount != 1:
                    return False
            if file_id is not None:
                await conn.execute("UPDATE files SET downloads = downloads + 1 WHERE id = ?", (file_id,))
            else:
                await conn.execute(
                    "UPDATE files SET downloads = downloads + 1 WHERE id = "
                    "(SELECT file_id FROM links WHERE id = ?)", (link_id,))
            return True
        return bool(await self._tx(work))

    async def finish_download(
        self, *, link: LinkRecord, client: str, sent: int, status: str, file_id: int | None = None,
    ) -> None:
        """Records one download. ``file_id`` is the file actually served: for a bundle link this
        is whichever item the caller requested, not ``link.file_id`` (the bundle's nominal first
        file) — otherwise every item's bytes/download stats would land on that one file."""
        served_file_id = file_id if file_id is not None else link.file_id

        async def work(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "INSERT INTO downloads (tenant_id, link_id, file_id, at, client, bytes, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (link.tenant_id, link.id, served_file_id, self.now(), client[:64], sent, status[:16]))
            await conn.execute(
                "UPDATE files SET bytes_served = bytes_served + ? WHERE id = ? AND tenant_id = ?",
                (sent, served_file_id, link.tenant_id))
        await self._tx(work)

    # ------------------------------------------------------------------ expiration
    async def expire_due(self) -> list[tuple[int, str]]:
        """Deletes expired files; returns (blob_id, storage_key) of blobs no file uses any more."""
        now = self.now()
        rows = await self._fetchall(
            "SELECT id, tenant_id FROM files WHERE deleted_at IS NULL AND expires_at IS NOT NULL "
            "AND expires_at <= ? LIMIT 1000", (now,))
        orphans: list[tuple[int, str]] = []
        by_tenant: dict[int, list[int]] = {}
        for row in rows:
            by_tenant.setdefault(row["tenant_id"], []).append(row["id"])
        for tenant_id, ids in by_tenant.items():
            orphans += await self.for_tenant(tenant_id).delete_files(ids, actor="system:expiry")
        return orphans

    async def orphan_blobs(self) -> list[tuple[int, str]]:
        rows = await self._fetchall("SELECT id, storage_key FROM blobs WHERE refcount = 0")
        return [(r["id"], r["storage_key"]) for r in rows]

    async def forget_blobs(self, blob_ids: Iterable[int]) -> list[int]:
        """Deletes blob rows that are still unreferenced; returns the IDs actually removed.

        Callers delete the blob from the backend only for returned IDs, while holding the
        service's blob lock (see zikomedia/service.py), so a concurrent upload of the same
        content can never lose its data.
        """
        ids = [int(i) for i in blob_ids]
        if not ids:
            return []

        async def work(conn: aiosqlite.Connection) -> list[int]:
            removed: list[int] = []
            for blob_id in ids:
                async with conn.execute(
                    "DELETE FROM blobs WHERE id = ? AND refcount = 0 AND NOT EXISTS "
                    "(SELECT 1 FROM files WHERE blob_id = ? AND deleted_at IS NULL) RETURNING id",
                    (blob_id, blob_id)) as cur:
                    if await cur.fetchone() is not None:
                        removed.append(blob_id)
            return removed
        return list(await self._tx(work))

    async def prune(self, *, download_days: int = 365, audit_days: int = 365) -> None:
        now = self.clock()

        async def work(conn: aiosqlite.Connection) -> None:
            await conn.execute("DELETE FROM login_tokens WHERE expires_at <= ? OR used_at IS NOT NULL",
                               (iso(now),))
            await conn.execute("DELETE FROM sessions WHERE expires_at <= ? OR revoked_at IS NOT NULL",
                               (iso(now - timedelta(days=1)),))
            await conn.execute("DELETE FROM downloads WHERE at <= ?",
                               (iso(now - timedelta(days=download_days)),))
            await conn.execute("DELETE FROM audit WHERE at <= ?", (iso(now - timedelta(days=audit_days)),))
        await self._tx(work)

    # ------------------------------------------------------------------ panel auth
    async def issue_login_token(self, *, user_id: int, scope: int) -> str:
        token = secrets.token_urlsafe(32)
        expires = iso(self.clock() + timedelta(minutes=LOGIN_TOKEN_MINUTES))

        async def work(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "INSERT INTO login_tokens (token_hash, user_id, scope, expires_at) VALUES (?, ?, ?, ?)",
                (token_hash(token), user_id, scope, expires))
        await self._tx(work)
        return token

    async def peek_login_token(self, token: str) -> bool:
        """True if ``token`` could still be consumed (read-only; never marks it used).

        Used to show a confirmation page before the token is spent, so an automated GET request
        (a link-preview fetcher, a proxy log replay) cannot burn a one-time login link by itself.
        """
        row = await self._fetchone(
            "SELECT 1 FROM login_tokens WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
            (token_hash(token), self.now()))
        return row is not None

    async def consume_login_token(self, token: str, *, client: str) -> tuple[str, Session] | None:
        """Single use: returns (session id, session) or None."""
        now = self.now()

        async def work(conn: aiosqlite.Connection) -> tuple[str, Session] | None:
            async with conn.execute(
                "UPDATE login_tokens SET used_at = ? WHERE token_hash = ? AND used_at IS NULL "
                "AND expires_at > ? RETURNING user_id, scope", (now, token_hash(token), now)) as cur:
                row = await cur.fetchone()
            if row is None:
                return None
            sid = secrets.token_urlsafe(32)
            csrf = secrets.token_urlsafe(24)
            expires = iso(self.clock() + timedelta(hours=SESSION_HOURS))
            await conn.execute(
                "INSERT INTO sessions (id_hash, user_id, scope, csrf, created_at, expires_at, "
                "last_seen, client) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (token_hash(sid), row["user_id"], row["scope"], csrf, now, expires, now, client[:64]))
            await conn.execute(
                "INSERT INTO audit (tenant_id, actor, action, target, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
                (max(row["scope"], 0), f"user:{row['user_id']}", "panel.login", "", client[:64], now))
            return sid, Session(row["user_id"], row["scope"], csrf, expires)
        return await self._tx(work)

    async def get_session(self, sid: str) -> Session | None:
        if not sid or len(sid) > 128:
            return None
        row = await self._fetchone(
            "SELECT user_id, scope, csrf, expires_at FROM sessions WHERE id_hash = ? "
            "AND revoked_at IS NULL AND expires_at > ?", (token_hash(sid), self.now()))
        if row is None:
            return None
        return Session(row["user_id"], row["scope"], row["csrf"], row["expires_at"])

    async def revoke_session(self, sid: str) -> None:
        now = self.now()

        async def work(conn: aiosqlite.Connection) -> None:
            await conn.execute("UPDATE sessions SET revoked_at = ? WHERE id_hash = ?", (now, token_hash(sid)))
        await self._tx(work)

    async def revoke_user_sessions(self, user_id: int, scope: int) -> int:
        now = self.now()

        async def work(conn: aiosqlite.Connection) -> int:
            async with conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND scope = ? AND revoked_at IS NULL",
                (now, user_id, scope)) as cur:
                return max(cur.rowcount, 0)
        return int(await self._tx(work))

    async def list_sessions(self, scope: int | None) -> list[dict[str, Any]]:
        sql = ("SELECT user_id, scope, created_at, last_seen, expires_at, client FROM sessions "
               "WHERE revoked_at IS NULL AND expires_at > ?")
        params: list[Any] = [self.now()]
        if scope is not None:
            sql += " AND scope = ?"
            params.append(scope)
        return [dict(r) for r in await self._fetchall(sql + " ORDER BY created_at DESC LIMIT 100", params)]

    async def purge_tenant(self, tenant_id: int) -> list[tuple[int, str]]:
        """Deletes every row of ONE tenant (files, links, users, audit, sessions, settings...).

        Only meaningful for a child bot (tenant_id > 0): removing it from ZIKO Media means its
        former owner's data must not reappear if the same Telegram bot is connected by someone
        else later. Returns (blob_id, storage_key) of every blob that was in use, so the caller
        removes the backend files too (the rows are already gone; nothing else can reference them).
        """
        if tenant_id <= 0:
            raise ValueError("purge_tenant refuses tenant_id 0 (the master bot) or below")
        tid = tenant_id

        async def work(conn: aiosqlite.Connection) -> list[tuple[int, str]]:
            async with conn.execute("SELECT id, storage_key FROM blobs WHERE tenant_id = ?", (tid,)) as cur:
                blobs = [(int(r["id"]), str(r["storage_key"])) for r in await cur.fetchall()]
            for table in ("downloads", "link_files", "links", "scheduled_deletes", "required_channels",
                          "users", "audit", "files", "blobs", "tenant_settings"):
                await conn.execute(f"DELETE FROM {table} WHERE tenant_id = ?", (tid,))  # noqa: S608
            await conn.execute("DELETE FROM sessions WHERE scope = ?", (tid,))
            await conn.execute("DELETE FROM login_tokens WHERE scope = ?", (tid,))
            await conn.execute(
                "INSERT INTO audit (tenant_id, actor, action, target, detail, at) VALUES (0, ?, ?, ?, ?, ?)",
                ("system", "tenant.purge", str(tid), f"{len(blobs)} blob(s)", self.now()))
            return blobs
        return list(await self._tx(work))

    # ------------------------------------------------------------------ platform-wide views
    async def tenant_ids(self) -> list[int]:
        rows = await self._fetchall(
            "SELECT tenant_id FROM tenant_settings UNION SELECT DISTINCT tenant_id FROM files ORDER BY 1")
        return [int(r[0]) for r in rows]

    async def global_stats(self) -> dict[str, int]:
        row = await self._fetchone(
            "SELECT (SELECT COUNT(*) FROM files WHERE deleted_at IS NULL) AS files, "
            "(SELECT COALESCE(SUM(size), 0) FROM blobs WHERE refcount > 0) AS stored, "
            "(SELECT COALESCE(SUM(size), 0) FROM files WHERE deleted_at IS NULL) AS logical, "
            "(SELECT COALESCE(SUM(downloads), 0) FROM files) AS downloads, "
            "(SELECT COALESCE(SUM(bytes_served), 0) FROM files) AS bandwidth, "
            "(SELECT COUNT(DISTINCT tenant_id) FROM files WHERE deleted_at IS NULL) AS tenants, "
            "(SELECT COUNT(*) FROM users) AS users")
        return {k: int(row[k]) for k in row.keys()}

    async def per_tenant_usage(self) -> dict[int, dict[str, int]]:
        rows = await self._fetchall(
            "SELECT t.tenant_id, "
            "(SELECT COUNT(*) FROM files f WHERE f.tenant_id = t.tenant_id AND f.deleted_at IS NULL) AS files, "
            "(SELECT COALESCE(SUM(size), 0) FROM blobs b WHERE b.tenant_id = t.tenant_id AND b.refcount > 0) AS stored, "
            "(SELECT COALESCE(SUM(downloads), 0) FROM files f WHERE f.tenant_id = t.tenant_id) AS downloads, "
            "(SELECT COALESCE(SUM(bytes_served), 0) FROM files f WHERE f.tenant_id = t.tenant_id) AS bandwidth "
            "FROM (SELECT tenant_id FROM tenant_settings UNION SELECT DISTINCT tenant_id FROM files) t")
        return {int(r["tenant_id"]): {k: int(r[k]) for k in ("files", "stored", "downloads", "bandwidth")}
                for r in rows}

    async def audit_global(self, *, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
        rows = await self._fetchall(
            "SELECT tenant_id, actor, action, target, detail, at FROM audit ORDER BY id DESC "
            "LIMIT ? OFFSET ?", (limit, offset))
        return [dict(r) for r in rows]

    async def audit_platform(self, actor: str, action: str, target: str = "", detail: str = "") -> None:
        now = self.now()

        async def work(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "INSERT INTO audit (tenant_id, actor, action, target, detail, at) VALUES (0, ?, ?, ?, ?, ?)",
                (actor[:64], action[:64], target[:128], detail[:500], now))
        await self._tx(work)


class TenantFiles:
    """All file operations of ONE tenant. Never accepts a tenant_id from the caller."""

    def __init__(self, store: FileStore, tenant_id: int) -> None:
        self.store = store
        self.tenant_id = tenant_id

    # ------------------------------------------------------------------ settings
    async def settings(self) -> TenantSettings:
        row = await self.store._fetchone("SELECT * FROM tenant_settings WHERE tenant_id = ?", (self.tenant_id,))
        d = self.store.defaults
        if row is None:
            return TenantSettings(self.tenant_id, True, False, "owner", 0, d["default_expiry_days"],
                                  d["quota_mb"], "", True, None, None, None, web_limit_mb=d["max_file_mb"])

        return TenantSettings(
            tenant_id=self.tenant_id, enabled=bool(row["enabled"]), suspended=bool(row["suspended"]),
            upload_policy=row["upload_policy"],
            max_file_mb=row["max_file_mb"] or 0,
            default_expiry_days=(row["default_expiry_days"] if row["default_expiry_days"] is not None
                                 else d["default_expiry_days"]),
            quota_mb=row["quota_mb"] if row["quota_mb"] is not None else d["quota_mb"],
            brand_name=row["brand_name"], delete_original=bool(row["delete_original"]),
            custom_max_file_mb=row["max_file_mb"], custom_default_expiry_days=row["default_expiry_days"],
            custom_quota_mb=row["quota_mb"], protect_content=bool(row["protect_content"]),
            autodelete_seconds=int(row["autodelete_seconds"]), web_limit_mb=d["max_file_mb"],
            per_user_quota_mb=int(row["per_user_quota_mb"]) if "per_user_quota_mb" in row.keys() else 0,
        )

    _SETTING_FIELDS = frozenset({"enabled", "suspended", "upload_policy", "max_file_mb",
                                 "default_expiry_days", "quota_mb", "brand_name", "delete_original",
                                 "protect_content", "autodelete_seconds", "per_user_quota_mb"})

    async def update_settings(self, actor: str, **changes: Any) -> TenantSettings:
        unknown = set(changes) - self._SETTING_FIELDS
        if unknown:
            raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
        if "upload_policy" in changes and changes["upload_policy"] not in ("owner", "everyone"):
            raise ValueError("upload_policy must be owner or everyone")
        for key in ("max_file_mb", "quota_mb", "per_user_quota_mb"):  # 0 = unlimited, None = platform default
            if key in changes and changes[key] is not None and int(changes[key]) < 0:
                raise ValueError(f"{key} must not be negative")
        if "autodelete_seconds" in changes and not 0 <= int(changes["autodelete_seconds"]) <= 86400:
            raise ValueError("autodelete_seconds must be between 0 and 86400")
        if "default_expiry_days" in changes and changes["default_expiry_days"] is not None:
            value = int(changes["default_expiry_days"])
            if not 0 <= value <= self.store.max_expiry_days:
                raise ValueError("default_expiry_days is out of range")
        if "brand_name" in changes:
            name = " ".join(str(changes["brand_name"]).split())
            if len(name) > 64 or any(ch in name for ch in "<>{}"):
                raise ValueError("brand_name must be at most 64 characters, without <>{}")
            changes["brand_name"] = name
        now = self.store.now()
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "INSERT INTO tenant_settings (tenant_id, updated_at) VALUES (?, ?) "
                "ON CONFLICT (tenant_id) DO NOTHING", (tid, now))
            for key, value in changes.items():
                if isinstance(value, bool):
                    value = int(value)
                await conn.execute(f"UPDATE tenant_settings SET {key} = ?, updated_at = ? WHERE tenant_id = ?",
                                   (value, now, tid))
            await conn.execute(
                "INSERT INTO audit (tenant_id, actor, action, target, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
                (tid, actor[:64], "settings.update", "",
                 ", ".join(f"{k}={v}" for k, v in sorted(changes.items()))[:500], now))
        await self.store._tx(work)
        return await self.settings()

    # ------------------------------------------------------------------ usage & users
    async def uploader_usage(self, uploader_id: int) -> int:
        """Bytes of this user's own files actually stored on this server (their share of the bot's
        disk quota). Telegram-only files are excluded: they use no server disk at all. A best-effort
        number: cross-user deduplication savings are not split back out per uploader."""
        row = await self.store._fetchone(
            "SELECT COALESCE(SUM(f.size), 0) FROM files f WHERE f.tenant_id = ? AND f.uploader_id = ? "
            "AND f.deleted_at IS NULL AND f.storage = 'local'", (self.tenant_id, uploader_id))
        return int(row[0])

    async def usage(self) -> dict[str, int]:
        row = await self.store._fetchone(
            "SELECT (SELECT COUNT(*) FROM files WHERE tenant_id = ? AND deleted_at IS NULL) AS files, "
            "(SELECT COALESCE(SUM(size), 0) FROM blobs WHERE tenant_id = ? AND refcount > 0) AS stored, "
            "(SELECT COALESCE(SUM(downloads), 0) FROM files WHERE tenant_id = ?) AS downloads, "
            "(SELECT COALESCE(SUM(bytes_served), 0) FROM files WHERE tenant_id = ?) AS bandwidth, "
            "(SELECT COUNT(*) FROM users WHERE tenant_id = ?) AS users, "
            "(SELECT COUNT(*) FROM links WHERE tenant_id = ? AND revoked_at IS NULL) AS links",
            (self.tenant_id,) * 6)
        return {k: int(row[k]) for k in row.keys()}

    async def touch_user(self, user_id: int, *, uploaded: bool = False) -> bool:
        """Records the user; returns False when the user is banned in this tenant."""
        now = self.store.now()
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> bool:
            await conn.execute(
                "INSERT INTO users (tenant_id, user_id, first_seen, last_seen) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (tenant_id, user_id) DO UPDATE SET last_seen = excluded.last_seen",
                (tid, user_id, now, now))
            if uploaded:
                await conn.execute("UPDATE users SET uploads = uploads + 1 WHERE tenant_id = ? AND user_id = ?",
                                   (tid, user_id))
            async with conn.execute("SELECT banned FROM users WHERE tenant_id = ? AND user_id = ?",
                                    (tid, user_id)) as cur:
                row = await cur.fetchone()
            return not bool(row["banned"])
        return bool(await self.store._tx(work))

    async def is_banned(self, user_id: int) -> bool:
        row = await self.store._fetchone("SELECT banned FROM users WHERE tenant_id = ? AND user_id = ?",
                                         (self.tenant_id, user_id))
        return bool(row and row["banned"])

    async def set_banned(self, user_id: int, banned: bool, *, actor: str) -> None:
        now = self.store.now()
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "INSERT INTO users (tenant_id, user_id, first_seen, last_seen, banned) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (tenant_id, user_id) DO UPDATE SET banned = excluded.banned",
                (tid, user_id, now, now, int(banned)))
            await self._audit(conn, actor, "user.ban" if banned else "user.unban", str(user_id))
        await self.store._tx(work)

    async def count_users(self, *, banned: bool | None = None, exclude: int | None = None) -> int:
        """O(1) via the primary key index; use this instead of ``len(list_users(limit=...))``."""
        where, params = ["tenant_id = ?"], [self.tenant_id]
        if banned is not None:
            where.append("banned = ?")
            params.append(int(banned))
        if exclude is not None:
            where.append("user_id != ?")
            params.append(exclude)
        row = await self.store._fetchone(f"SELECT COUNT(*) FROM users WHERE {' AND '.join(where)}", params)
        return int(row[0])

    async def broadcast_targets(self, *, exclude: int) -> list[int]:
        """Non-banned user IDs other than ``exclude`` (the owner); only their IDs, nothing else."""
        rows = await self.store._fetchall(
            "SELECT user_id FROM users WHERE tenant_id = ? AND banned = 0 AND user_id != ? "
            "ORDER BY user_id", (self.tenant_id, exclude))
        return [int(r["user_id"]) for r in rows]

    async def list_users(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        rows = await self.store._fetchall(
            "SELECT u.user_id, u.first_seen, u.last_seen, u.uploads, u.banned, "
            "(SELECT COUNT(*) FROM files f WHERE f.tenant_id = u.tenant_id AND f.uploader_id = u.user_id "
            " AND f.deleted_at IS NULL) AS files "
            "FROM users u WHERE u.tenant_id = ? ORDER BY u.last_seen DESC LIMIT ? OFFSET ?",
            (self.tenant_id, limit, offset))
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ files
    def expiry_for(self, settings: TenantSettings, days: int | None = None) -> str | None:
        days = settings.default_expiry_days if days is None else days
        days = min(int(days), self.store.max_expiry_days)
        if days <= 0:
            return None
        return iso(self.store.clock() + timedelta(days=days))

    async def reusable_blob(self, tg_unique_id: str) -> tuple[int, str, int] | None:
        """(blob_id, sha256, size) of a stored copy of the same Telegram file in THIS tenant."""
        row = await self.store._fetchone(
            "SELECT b.id, b.sha256, b.size FROM files f JOIN blobs b ON b.id = f.blob_id "
            "WHERE f.tenant_id = ? AND b.tenant_id = ? AND f.tg_unique_id = ? AND b.refcount > 0 "
            "ORDER BY f.id DESC LIMIT 1", (self.tenant_id, self.tenant_id, tg_unique_id))
        return (row["id"], row["sha256"], row["size"]) if row else None

    async def add_file(
        self, *, uploader_id: int, sha256: str, size: int, storage_key: str, name: str, mime: str,
        kind: str, expires_at: str | None, tg_unique_id: str | None = None, tg_file_id: str | None = None,
        auto_named: bool = False,
    ) -> FileRecord:
        if kind not in KINDS:
            raise ValueError("unsupported kind")
        if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise ValueError("invalid sha256")
        now = self.store.now()
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> int:
            await conn.execute(
                "INSERT INTO blobs (tenant_id, sha256, size, storage_key, refcount, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?) ON CONFLICT (tenant_id, sha256) DO NOTHING",
                (tid, sha256, size, storage_key, now))
            await conn.execute("UPDATE blobs SET refcount = refcount + 1 WHERE tenant_id = ? AND sha256 = ?",
                               (tid, sha256))
            async with conn.execute("SELECT id FROM blobs WHERE tenant_id = ? AND sha256 = ?",
                                    (tid, sha256)) as cur:
                blob_id = (await cur.fetchone())["id"]
            async with conn.execute(
                "INSERT INTO files (tenant_id, uploader_id, blob_id, tg_unique_id, tg_file_id, name, mime, kind, "
                "size, created_at, expires_at, storage, auto_named) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'local', ?) RETURNING id",
                (tid, uploader_id, blob_id, tg_unique_id, tg_file_id, name, mime, kind, size, now,
                 expires_at, int(auto_named))) as cur:
                file_id = (await cur.fetchone())["id"]
            await self._audit(conn, f"user:{uploader_id}", "file.upload", str(file_id), f"{kind} {size} bytes")
            return int(file_id)
        file_id = await self.store._tx(work)
        record = await self.get_file(file_id)
        assert record is not None
        return record

    async def add_telegram_file(
        self, *, uploader_id: int, size: int, name: str, mime: str, kind: str, expires_at: str | None,
        tg_file_id: str, tg_unique_id: str | None = None, auto_named: bool = False,
    ) -> FileRecord:
        """A file kept only in Telegram (above the web limit): no blob, delivered by the bot."""
        if kind not in KINDS:
            raise ValueError("unsupported kind")
        if not tg_file_id:
            raise ValueError("tg_file_id is required")
        now = self.store.now()
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> int:
            async with conn.execute(
                "INSERT INTO files (tenant_id, uploader_id, blob_id, tg_unique_id, tg_file_id, name, mime, kind, "
                "size, created_at, expires_at, storage, auto_named) "
                "VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, 'telegram', ?) RETURNING id",
                (tid, uploader_id, tg_unique_id, tg_file_id, name, mime, kind, max(0, size), now,
                 expires_at, int(auto_named))) as cur:
                file_id = (await cur.fetchone())["id"]
            await self._audit(conn, f"user:{uploader_id}", "file.upload", str(file_id),
                              f"{kind} {size} bytes (telegram)")
            return int(file_id)
        record = await self.get_file(await self.store._tx(work))
        assert record is not None
        return record

    async def get_file(self, file_id: int, *, include_deleted: bool = False) -> FileRecord | None:
        sql = f"SELECT {_FILE_COLUMNS} FROM {_FILE_FROM} WHERE f.id = ? AND f.tenant_id = ?"
        if not include_deleted:
            sql += f" AND {_FILE_USABLE}"
        row = await self.store._fetchone(sql, (int(file_id), self.tenant_id))
        return _file(row) if row else None

    async def list_files(
        self, *, query: str = "", kind: str = "", uploader_id: int | None = None,
        status: str = "active", order: str = "new", limit: int = 50, offset: int = 0,
    ) -> tuple[list[FileRecord], int]:
        where = ["f.tenant_id = ?"]
        params: list[Any] = [self.tenant_id]
        now = self.store.now()
        if status == "active":
            where.append("f.deleted_at IS NULL AND (f.expires_at IS NULL OR f.expires_at > ?)")
            params.append(now)
        elif status == "deleted":
            where.append("f.deleted_at IS NOT NULL")
        elif status == "expiring":
            where.append("f.deleted_at IS NULL AND f.expires_at IS NOT NULL AND f.expires_at > ?")
            params.append(now)
        if query:
            where.append("f.name LIKE ? ESCAPE '\\'")
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"%{escaped[:100]}%")
        if kind in KINDS:
            where.append("f.kind = ?")
            params.append(kind)
        if uploader_id is not None:
            where.append("f.uploader_id = ?")
            params.append(uploader_id)
        order_sql = {"new": "f.id DESC", "old": "f.id ASC", "big": "f.size DESC",
                     "popular": "f.downloads DESC, f.id DESC",
                     "expiry": "f.expires_at IS NULL, f.expires_at ASC"}.get(order, "f.id DESC")
        clause = " AND ".join(where)
        total = (await self.store._fetchone(
            f"SELECT COUNT(*) FROM {_FILE_FROM} WHERE {clause}", params))[0]
        rows = await self.store._fetchall(
            f"SELECT {_FILE_COLUMNS} FROM {_FILE_FROM} WHERE {clause} "
            f"ORDER BY {order_sql} LIMIT ? OFFSET ?", [*params, max(1, min(limit, 500)), max(0, offset)])
        return [_file(r) for r in rows], int(total)

    async def set_file_expiry(self, file_id: int, expires_at: str | None, *, actor: str) -> bool:
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> bool:
            async with conn.execute(
                "UPDATE files SET expires_at = ? WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (expires_at, int(file_id), tid)) as cur:
                changed = cur.rowcount == 1
            if changed:
                await self._audit(conn, actor, "file.expiry", str(file_id), expires_at or "never")
            return changed
        return bool(await self.store._tx(work))

    async def delete_files(self, file_ids: Iterable[int], *, actor: str) -> list[tuple[int, str]]:
        """Soft-deletes files of THIS tenant, revokes their links and releases their blobs.

        Returns (blob_id, storage_key) of blobs that are no longer referenced: the caller removes
        them from the backend and then calls :meth:`FileStore.forget_blobs`.
        """
        ids = sorted({int(i) for i in file_ids})
        if not ids:
            return []
        now = self.store.now()
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> list[tuple[int, str]]:
            released: list[tuple[int, str]] = []
            for file_id in ids:
                async with conn.execute(
                    "UPDATE files SET deleted_at = ? WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL "
                    "RETURNING blob_id", (now, file_id, tid)) as cur:
                    row = await cur.fetchone()
                if row is None:
                    continue  # other tenant, unknown or already deleted: indistinguishable
                # Single-file links die with their file; a bundle lives while any of its files remains.
                await conn.execute(
                    "UPDATE links SET revoked_at = ? WHERE file_id = ? AND tenant_id = ? AND revoked_at IS NULL "
                    "AND id NOT IN (SELECT link_id FROM link_files WHERE tenant_id = ?)",
                    (now, file_id, tid, tid))
                async with conn.execute(
                    "UPDATE blobs SET refcount = refcount - 1 WHERE id = ? AND tenant_id = ? AND refcount > 0 "
                    "RETURNING id, refcount, storage_key", (row["blob_id"], tid)) as cur:
                    blob = await cur.fetchone()
                if blob is not None and blob["refcount"] == 0:
                    released.append((int(blob["id"]), str(blob["storage_key"])))
                await conn.execute("DELETE FROM file_reactions WHERE tenant_id = ? AND file_id = ?", (tid, file_id))
                await self._audit(conn, actor, "file.delete", str(file_id))
            return released
        return list(await self.store._tx(work))

    # ------------------------------------------------------------------ links
    async def create_link(
        self, file_id: int, *, created_by: int, expires_days: int | None = None,
        max_downloads: int | None = None, password: str | None = None, actor: str | None = None,
    ) -> tuple[LinkRecord, str]:
        file = await self.get_file(file_id)
        if file is None:
            raise NotFound("file not found")
        if max_downloads is not None and not 1 <= int(max_downloads) <= 1_000_000:
            raise ValueError("max_downloads must be between 1 and 1000000")
        expires_at: str | None = None
        if expires_days is not None and int(expires_days) > 0:
            expires_at = iso(self.store.clock() + timedelta(days=min(int(expires_days), self.store.max_expiry_days)))
        if file.expires_at and (expires_at is None or expires_at > file.expires_at):
            expires_at = file.expires_at  # a link never outlives its file
        password_hash = None
        if password:
            if not 4 <= len(password) <= 128:
                raise ValueError("password must be 4 to 128 characters")
            password_hash = await asyncio.to_thread(hash_password, password)
        token = secrets.token_urlsafe(LINK_TOKEN_BYTES)
        now = self.store.now()
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> int:
            async with conn.execute(
                "INSERT INTO links (tenant_id, file_id, token_hash, password_hash, expires_at, max_downloads, "
                "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (tid, file.id, token_hash(token), password_hash, expires_at,
                 int(max_downloads) if max_downloads else None, created_by, now)) as cur:
                link_id = (await cur.fetchone())["id"]
            await self._audit(conn, actor or f"user:{created_by}", "link.create", str(link_id),
                              f"file={file.id} password={'yes' if password_hash else 'no'} "
                              f"limit={max_downloads or '-'} expires={expires_at or 'never'}")
            return int(link_id)
        link_id = await self.store._tx(work)
        link = await self.get_link(link_id)
        assert link is not None
        return link, token

    async def create_bundle_link(
        self, file_ids: Iterable[int], *, created_by: int, expires_days: int | None = None,
        max_downloads: int | None = None, password: str | None = None, actor: str | None = None,
    ) -> tuple[LinkRecord, str]:
        """One link for several files of THIS tenant (kept in the given order)."""
        ids = list(dict.fromkeys(int(i) for i in file_ids))
        if not 1 <= len(ids) <= 100:
            raise ValueError("a bundle holds 1 to 100 files")
        for file_id in ids:
            if await self.get_file(file_id) is None:
                raise NotFound("file not found")
        link, token = await self.create_link(ids[0], created_by=created_by, expires_days=expires_days,
                                             max_downloads=max_downloads, password=password, actor=actor)
        if len(ids) == 1:
            return link, token
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> None:
            for position, file_id in enumerate(ids):
                await conn.execute(
                    "INSERT INTO link_files (link_id, tenant_id, file_id, position) VALUES (?, ?, ?, ?)",
                    (link.id, tid, file_id, position))
            await self._audit(conn, actor or f"user:{created_by}", "link.bundle", str(link.id), f"{len(ids)} files")
        await self.store._tx(work)
        return link, token

    # ------------------------------------------------------------------ forced join
    MAX_CHANNELS = 5

    async def required_channels(self) -> list[dict[str, Any]]:
        rows = await self.store._fetchall(
            "SELECT chat_id, title, invite_url, added_at FROM required_channels WHERE tenant_id = ? "
            "ORDER BY added_at", (self.tenant_id,))
        return [dict(r) for r in rows]

    async def add_required_channel(self, *, chat_id: int, title: str, invite_url: str, actor: str) -> None:
        if not invite_url.startswith("https://t.me/"):
            raise ValueError("invite_url must be a t.me link")
        current = await self.required_channels()
        if len(current) >= self.MAX_CHANNELS and all(c["chat_id"] != chat_id for c in current):
            raise ValueError(f"at most {self.MAX_CHANNELS} channels")
        now = self.store.now()
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "INSERT INTO required_channels (tenant_id, chat_id, title, invite_url, added_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (tenant_id, chat_id) DO UPDATE SET "
                "title = excluded.title, invite_url = excluded.invite_url",
                (tid, int(chat_id), title[:128], invite_url[:256], now))
            await self._audit(conn, actor, "channel.add", str(chat_id), title[:128])
        await self.store._tx(work)

    async def remove_required_channel(self, chat_id: int, *, actor: str) -> bool:
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> bool:
            async with conn.execute("DELETE FROM required_channels WHERE tenant_id = ? AND chat_id = ?",
                                    (tid, int(chat_id))) as cur:
                removed = cur.rowcount == 1
            if removed:
                await self._audit(conn, actor, "channel.remove", str(chat_id))
            return removed
        return bool(await self.store._tx(work))

    # ------------------------------------------------------------------ automatic deletion
    async def schedule_deletes(self, chat_id: int, message_ids: Iterable[int], seconds: int) -> None:
        at = iso(self.store.clock() + timedelta(seconds=max(1, int(seconds))))
        tid = self.tenant_id
        ids = [int(m) for m in message_ids]

        async def work(conn: aiosqlite.Connection) -> None:
            for message_id in ids:
                await conn.execute(
                    "INSERT INTO scheduled_deletes (tenant_id, chat_id, message_id, delete_at) VALUES (?, ?, ?, ?)",
                    (tid, int(chat_id), message_id, at))
        await self.store._tx(work)

    async def due_deletes(self, limit: int = 200) -> list[tuple[int, int, int]]:
        """(row id, chat id, message id) of messages to delete now."""
        rows = await self.store._fetchall(
            "SELECT id, chat_id, message_id FROM scheduled_deletes WHERE tenant_id = ? AND delete_at <= ? "
            "ORDER BY delete_at LIMIT ?", (self.tenant_id, self.store.now(), limit))
        return [(int(r["id"]), int(r["chat_id"]), int(r["message_id"])) for r in rows]

    async def forget_deletes(self, row_ids: Iterable[int]) -> None:
        ids = [int(i) for i in row_ids]
        if not ids:
            return
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> None:
            for row_id in ids:
                await conn.execute("DELETE FROM scheduled_deletes WHERE id = ? AND tenant_id = ?", (row_id, tid))
        await self.store._tx(work)

    # ------------------------------------------------------------------ reactions & comments
    async def set_reaction(self, file_id: int, user_id: int, reaction: str) -> tuple[int, int]:
        """Sets ``user_id``'s like/dislike on a file; clicking the same reaction again clears it.

        Returns the file's (likes, dislikes) counts after the change.
        """
        if reaction not in ("like", "dislike"):
            raise ValueError("unsupported reaction")
        now = self.store.now()
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> None:
            async with conn.execute(
                "DELETE FROM file_reactions WHERE tenant_id = ? AND file_id = ? AND user_id = ? AND reaction = ?",
                (tid, file_id, user_id, reaction)) as cur:
                cleared = cur.rowcount == 1
            if not cleared:  # was not already this reaction: set it (replacing any other)
                await conn.execute(
                    "INSERT OR REPLACE INTO file_reactions (tenant_id, file_id, user_id, reaction, created_at) "
                    "VALUES (?, ?, ?, ?, ?)", (tid, file_id, user_id, reaction, now))
        await self.store._tx(work)
        return await self.reaction_counts(file_id)

    async def reaction_counts(self, file_id: int) -> tuple[int, int]:
        row = await self.store._fetchone(
            "SELECT SUM(reaction = 'like') AS likes, SUM(reaction = 'dislike') AS dislikes "
            "FROM file_reactions WHERE tenant_id = ? AND file_id = ?", (self.tenant_id, int(file_id)))
        return (int(row["likes"] or 0), int(row["dislikes"] or 0)) if row else (0, 0)

    async def get_link(self, link_id: int) -> LinkRecord | None:
        row = await self.store._fetchone(
            f"SELECT {_LINK_COLUMNS} FROM links l WHERE l.id = ? AND l.tenant_id = ?", (int(link_id), self.tenant_id))
        return _link(row) if row else None

    async def list_links(self, *, file_id: int | None = None, active_only: bool = False,
                         limit: int = 100, offset: int = 0) -> list[tuple[LinkRecord, str]]:
        where = ["l.tenant_id = ?", "f.tenant_id = ?"]
        params: list[Any] = [self.tenant_id, self.tenant_id]
        if file_id is not None:
            where.append("l.file_id = ?")
            params.append(int(file_id))
        if active_only:
            where.append("l.revoked_at IS NULL AND (l.expires_at IS NULL OR l.expires_at > ?) "
                         "AND f.deleted_at IS NULL")
            params.append(self.store.now())
        rows = await self.store._fetchall(
            f"SELECT {_LINK_COLUMNS}, f.name AS file_name FROM links l JOIN files f ON f.id = l.file_id "
            f"WHERE {' AND '.join(where)} ORDER BY l.id DESC LIMIT ? OFFSET ?", [*params, limit, offset])
        return [(_link(r), r["file_name"]) for r in rows]

    async def revoke_link(self, link_id: int, *, actor: str) -> bool:
        now = self.store.now()
        tid = self.tenant_id

        async def work(conn: aiosqlite.Connection) -> bool:
            async with conn.execute(
                "UPDATE links SET revoked_at = ? WHERE id = ? AND tenant_id = ? AND revoked_at IS NULL",
                (now, int(link_id), tid)) as cur:
                changed = cur.rowcount == 1
            if changed:
                await self._audit(conn, actor, "link.revoke", str(link_id))
            return changed
        return bool(await self.store._tx(work))

    # ------------------------------------------------------------------ analytics & audit
    async def downloads_by_day(self, days: int = 30) -> list[tuple[str, int, int]]:
        since = iso(self.store.clock() - timedelta(days=days))
        rows = await self.store._fetchall(
            "SELECT substr(at, 1, 10) AS day, COUNT(*) AS n, COALESCE(SUM(bytes), 0) AS bytes FROM downloads "
            "WHERE tenant_id = ? AND at >= ? GROUP BY day ORDER BY day", (self.tenant_id, since))
        return [(r["day"], int(r["n"]), int(r["bytes"])) for r in rows]

    async def top_files(self, limit: int = 10) -> list[FileRecord]:
        files, _ = await self.list_files(order="popular", limit=limit, status="all")
        return files

    async def audit_log(self, *, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
        rows = await self.store._fetchall(
            "SELECT tenant_id, actor, action, target, detail, at FROM audit WHERE tenant_id = ? "
            "ORDER BY id DESC LIMIT ? OFFSET ?", (self.tenant_id, limit, offset))
        return [dict(r) for r in rows]

    async def audit(self, actor: str, action: str, target: str = "", detail: str = "") -> None:
        async def work(conn: aiosqlite.Connection) -> None:
            await self._audit(conn, actor, action, target, detail)
        await self.store._tx(work)

    async def _audit(self, conn: aiosqlite.Connection, actor: str, action: str,
                     target: str = "", detail: str = "") -> None:
        await conn.execute(
            "INSERT INTO audit (tenant_id, actor, action, target, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
            (self.tenant_id, actor[:64], action[:64], target[:128], detail[:500], self.store.now()))
