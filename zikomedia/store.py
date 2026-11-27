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
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(TIME_FORMAT)


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, TIME_FORMAT).replace(tzinfo=UTC)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, **_SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest_b64)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt_b64), **_SCRYPT)
    except (ValueError, TypeError):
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
    max_file_mb: int
    default_expiry_days: int
    quota_mb: int
    brand_name: str
    delete_original: bool
    custom_max_file_mb: int | None
    custom_default_expiry_days: int | None
    custom_quota_mb: int | None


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
    "f.expires_at, f.deleted_at, f.downloads, f.bytes_served, "
    "COALESCE(b.sha256, '') AS sha256, COALESCE(b.storage_key, '') AS storage_key"
)
# Deleted files may outlive their blob row, hence the LEFT JOIN (tenant checked on both sides).
_FILE_FROM = "files f LEFT JOIN blobs b ON b.id = f.blob_id AND b.tenant_id = f.tenant_id"
_LINK_COLUMNS = (
    "l.id, l.tenant_id, l.file_id, l.expires_at, l.max_downloads, l.downloads, l.revoked_at, "
    "l.created_by, l.created_at, l.password_hash"
)
KINDS = ("document", "video", "audio", "voice", "animation", "video_note", "photo")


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
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ lifecycle
    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        conn = await aiosqlite.connect(str(self.path), isolation_level=None)
        os.chmod(self.path, 0o600)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA busy_timeout=5000")
        self._conn = conn
        await self.migrate()

    async def migrate(self) -> int:
        conn = self._require()
        async with conn.execute("PRAGMA user_version") as cur:
            current = int((await cur.fetchone())[0])
        if current > LATEST:
            raise FilesStoreError(
                f"files.sqlite3 schema v{current} is newer than this release (v{LATEST})")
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

    async def schema_version(self) -> int:
        async with self._require().execute("PRAGMA user_version") as cur:
            return int((await cur.fetchone())[0])

    async def close(self) -> None:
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

    async def _fetchone(self, sql: str, params: Sequence[Any] = ()) -> Any:
        async with self._require().execute(sql, tuple(params)) as cur:
            return await cur.fetchone()

    async def _fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[Any]:
        async with self._require().execute(sql, tuple(params)) as cur:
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

    # ------------------------------------------------------------------ public links
    async def resolve_link(self, token: str) -> LinkView:
        row = await self._fetchone(
            f"SELECT {_LINK_COLUMNS}, f.id AS f_id, f.uploader_id, f.blob_id, f.name, f.mime, f.kind, "
            "f.size, f.created_at AS f_created_at, f.expires_at AS f_expires_at, f.deleted_at, "
            "f.downloads AS f_downloads, f.bytes_served, COALESCE(b.sha256, '') AS sha256, "
            "COALESCE(b.storage_key, '') AS storage_key, "
            "COALESCE(s.suspended, 0) AS suspended, COALESCE(s.enabled, 1) AS t_enabled, "
            "COALESCE(s.brand_name, '') AS brand_name "
            "FROM links l JOIN files f ON f.id = l.file_id AND f.tenant_id = l.tenant_id "
            "LEFT JOIN blobs b ON b.id = f.blob_id AND b.tenant_id = f.tenant_id "
            "LEFT JOIN tenant_settings s ON s.tenant_id = l.tenant_id WHERE l.token_hash = ?",
            (token_hash(token),),
        )
        if row is None:
            return LinkView("not_found")
        link = _link(row)
        file = FileRecord(
            id=row["f_id"], tenant_id=row["tenant_id"], uploader_id=row["uploader_id"],
            blob_id=row["blob_id"], name=row["name"], mime=row["mime"], kind=row["kind"],
            size=row["size"], created_at=row["f_created_at"], expires_at=row["f_expires_at"],
            deleted_at=row["deleted_at"], downloads=row["f_downloads"], bytes_served=row["bytes_served"],
            sha256=row["sha256"], storage_key=row["storage_key"],
        )
        return self._judge(link, file, row)

    def _judge(self, link: LinkRecord, file: FileRecord, row: Any) -> LinkView:
        now = self.now()
        common = {"link": link, "file": file, "password_hash": row["password_hash"],
                  "brand_name": row["brand_name"]}
        if row["suspended"] or not row["t_enabled"]:
            return LinkView("suspended", **common)
        if file.deleted_at:
            return LinkView("deleted", **common)
        if link.revoked_at:
            return LinkView("revoked", **common)
        if (link.expires_at and link.expires_at <= now) or (file.expires_at and file.expires_at <= now):
            return LinkView("expired", **common)
        if link.max_downloads is not None and link.downloads >= link.max_downloads:
            return LinkView("exhausted", **common)
        return LinkView("ok", **common)

    async def start_download(self, link_id: int) -> bool:
        """Atomically counts one download; False when the limit was reached meanwhile."""
        async def work(conn: aiosqlite.Connection) -> bool:
            async with conn.execute(
                "UPDATE links SET downloads = downloads + 1 WHERE id = ? AND revoked_at IS NULL "
                "AND (max_downloads IS NULL OR downloads < max_downloads)", (link_id,),
            ) as cur:
                if cur.rowcount != 1:
                    return False
            await conn.execute(
                "UPDATE files SET downloads = downloads + 1 WHERE id = "
                "(SELECT file_id FROM links WHERE id = ?)", (link_id,))
            return True
        return bool(await self._tx(work))

    async def finish_download(
        self, *, link: LinkRecord, client: str, sent: int, status: str,
    ) -> None:
        async def work(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "INSERT INTO downloads (tenant_id, link_id, file_id, at, client, bytes, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (link.tenant_id, link.id, link.file_id, self.now(), client[:64], sent, status[:16]))
            await conn.execute(
                "UPDATE files SET bytes_served = bytes_served + ? WHERE id = ? AND tenant_id = ?",
                (sent, link.file_id, link.tenant_id))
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
            return TenantSettings(self.tenant_id, True, False, "owner", d["max_file_mb"],
                                  d["default_expiry_days"], d["quota_mb"], "", True, None, None, None)
        return TenantSettings(
            tenant_id=self.tenant_id, enabled=bool(row["enabled"]), suspended=bool(row["suspended"]),
            upload_policy=row["upload_policy"],
            max_file_mb=min(row["max_file_mb"] or d["max_file_mb"], d["max_file_mb"]),
            default_expiry_days=(row["default_expiry_days"] if row["default_expiry_days"] is not None
                                 else d["default_expiry_days"]),
            quota_mb=row["quota_mb"] or d["quota_mb"], brand_name=row["brand_name"],
            delete_original=bool(row["delete_original"]),
            custom_max_file_mb=row["max_file_mb"], custom_default_expiry_days=row["default_expiry_days"],
            custom_quota_mb=row["quota_mb"],
        )

    _SETTING_FIELDS = frozenset({"enabled", "suspended", "upload_policy", "max_file_mb",
                                 "default_expiry_days", "quota_mb", "brand_name", "delete_original"})

    async def update_settings(self, actor: str, **changes: Any) -> TenantSettings:
        unknown = set(changes) - self._SETTING_FIELDS
        if unknown:
            raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
        if "upload_policy" in changes and changes["upload_policy"] not in ("owner", "everyone"):
            raise ValueError("upload_policy must be owner or everyone")
        for key in ("max_file_mb", "quota_mb"):
            if key in changes and changes[key] is not None and int(changes[key]) <= 0:
                raise ValueError(f"{key} must be positive")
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
        kind: str, expires_at: str | None, tg_unique_id: str | None = None,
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
                "INSERT INTO files (tenant_id, uploader_id, blob_id, tg_unique_id, name, mime, kind, size, "
                "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (tid, uploader_id, blob_id, tg_unique_id, name, mime, kind, size, now, expires_at)) as cur:
                file_id = (await cur.fetchone())["id"]
            await self._audit(conn, f"user:{uploader_id}", "file.upload", str(file_id), f"{kind} {size} bytes")
            return int(file_id)
        file_id = await self.store._tx(work)
        record = await self.get_file(file_id)
        assert record is not None
        return record

    async def get_file(self, file_id: int, *, include_deleted: bool = False) -> FileRecord | None:
        sql = f"SELECT {_FILE_COLUMNS} FROM {_FILE_FROM} WHERE f.id = ? AND f.tenant_id = ?"
        if not include_deleted:
            sql += " AND f.deleted_at IS NULL AND b.id IS NOT NULL"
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
                await conn.execute(
                    "UPDATE links SET revoked_at = ? WHERE file_id = ? AND tenant_id = ? AND revoked_at IS NULL",
                    (now, file_id, tid))
                async with conn.execute(
                    "UPDATE blobs SET refcount = refcount - 1 WHERE id = ? AND tenant_id = ? AND refcount > 0 "
                    "RETURNING id, refcount, storage_key", (row["blob_id"], tid)) as cur:
                    blob = await cur.fetchone()
                if blob is not None and blob["refcount"] == 0:
                    released.append((int(blob["id"]), str(blob["storage_key"])))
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
