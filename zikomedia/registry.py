"""Child bots of ZIKO Media: owner, username and the Fernet-encrypted token (bots.sqlite3)."""
from __future__ import annotations

import asyncio
import contextlib
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite
from cryptography.fernet import Fernet, InvalidToken


class RegistryError(RuntimeError):
    pass


class BotTaken(RegistryError):
    """The bot is already connected by another user."""


class LimitReached(RegistryError):
    """The user may not connect more bots."""


@dataclass(frozen=True, slots=True)
class BotRecord:
    bot_id: int
    user_id: int  # owner
    username: str
    enabled: bool
    created_at: str
    locked_by_admin: bool = False  # a platform administrator disabled it; the owner cannot undo this
    token: str = field(default="", repr=False)


def load_or_create_key(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as stream:
            stream.write(Fernet.generate_key())
            stream.flush()
            os.fsync(stream.fileno())
    os.chmod(path, 0o600)
    key = path.read_bytes().strip()
    try:
        Fernet(key)
    except (ValueError, TypeError):
        raise RegistryError("bot token key file is invalid") from None
    return key


class BotRegistry:
    def __init__(self, path: Path, key_path: Path, *, max_per_user: int = 1) -> None:
        self.path = Path(path)
        self.key_path = Path(key_path)
        self.max_per_user = max_per_user
        self._conn: aiosqlite.Connection | None = None
        self._fernet: Fernet | None = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._fernet = Fernet(load_or_create_key(self.key_path))
        conn = await aiosqlite.connect(str(self.path), isolation_level=None)
        try:
            await self._prepare(conn)
        except BaseException:
            # Same as FileStore (L-01, 1.6.5): never leave a connection (and its non-daemon worker
            # thread) behind when the database cannot be opened or upgraded.
            with contextlib.suppress(Exception):
                await conn.close()
            raise
        self._conn = conn

    async def _prepare(self, conn: aiosqlite.Connection) -> None:
        os.chmod(self.path, 0o600)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS bots ("
            " bot_id INTEGER PRIMARY KEY CHECK (bot_id > 0),"
            " user_id INTEGER NOT NULL CHECK (user_id > 0),"
            " username TEXT NOT NULL,"
            " token TEXT NOT NULL,"
            " enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),"
            " created_at TEXT NOT NULL)")
        await conn.execute("CREATE INDEX IF NOT EXISTS ix_bots_user ON bots (user_id)")
        async with conn.execute("PRAGMA table_info(bots)") as cur:
            columns = {row["name"] for row in await cur.fetchall()}
        if "locked_by_admin" not in columns:
            # Added after the initial release: an administrator's disable must stick even when
            # the owner taps "run" again, which needs its own flag (previously the owner's own
            # on/off switch and the admin's were the exact same column).
            await conn.execute(
                "ALTER TABLE bots ADD COLUMN locked_by_admin INTEGER NOT NULL DEFAULT 0 "
                "CHECK (locked_by_admin IN (0, 1))")

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require(self) -> aiosqlite.Connection:
        if self._conn is None or self._fernet is None:
            raise RegistryError("registry is not initialized")
        return self._conn

    def _record(self, row: aiosqlite.Row, reveal: bool) -> BotRecord:
        token = ""
        if reveal:
            assert self._fernet is not None
            try:
                token = self._fernet.decrypt(row["token"].encode("ascii")).decode("utf-8")
            except InvalidToken:
                raise RegistryError(f"token of bot {row['bot_id']} cannot be decrypted") from None
        return BotRecord(bot_id=row["bot_id"], user_id=row["user_id"], username=row["username"],
                         enabled=bool(row["enabled"]), created_at=row["created_at"],
                         locked_by_admin=bool(row["locked_by_admin"]), token=token)

    async def add(self, *, user_id: int, bot_id: int, username: str, token: str,
                  unlimited: bool = False) -> BotRecord:
        """Connects a bot (or refreshes the token of the caller's own bot)."""
        conn = self._require()
        assert self._fernet is not None
        encrypted = self._fernet.encrypt(token.encode("utf-8")).decode("ascii")
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        async with self._lock:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                async with conn.execute("SELECT user_id FROM bots WHERE bot_id = ?", (bot_id,)) as cur:
                    existing = await cur.fetchone()
                if existing is not None and existing["user_id"] != user_id:
                    raise BotTaken("bot is connected by another user")
                if existing is None and not unlimited:
                    async with conn.execute("SELECT COUNT(*) FROM bots WHERE user_id = ?", (user_id,)) as cur:
                        count = int((await cur.fetchone())[0])
                    if count >= self.max_per_user:
                        raise LimitReached("bot limit reached")
                await conn.execute(
                    "INSERT INTO bots (bot_id, user_id, username, token, enabled, created_at) "
                    "VALUES (?, ?, ?, ?, 1, ?) ON CONFLICT (bot_id) DO UPDATE SET "
                    "username = excluded.username, token = excluded.token, enabled = 1",
                    (bot_id, user_id, username, encrypted, now))
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
            await conn.execute("COMMIT")
        record = await self.get(bot_id)
        assert record is not None
        return record

    async def get(self, bot_id: int, *, reveal: bool = False) -> BotRecord | None:
        async with self._require().execute("SELECT * FROM bots WHERE bot_id = ?", (int(bot_id),)) as cur:
            row = await cur.fetchone()
        return self._record(row, reveal) if row else None

    async def list_tenants(self, *, reveal_tokens: bool = False, user_id: int | None = None) -> list[BotRecord]:
        sql, params = "SELECT * FROM bots", ()
        if user_id is not None:
            sql, params = sql + " WHERE user_id = ?", (int(user_id),)
        async with self._require().execute(sql + " ORDER BY created_at", params) as cur:
            rows = await cur.fetchall()
        return [self._record(r, reveal_tokens) for r in rows]

    async def set_tenant_enabled(self, bot_id: int, enabled: bool, *, by_admin: bool = False) -> bool:
        """Starts or stops one bot. ``by_admin=True`` is a platform-administrator action: disabling
        this way also locks the bot so the owner's own on/off switch cannot turn it back on, and
        enabling this way clears that lock. The owner's own toggle (``by_admin=False``) is refused
        outright while the lock is set — it never touches ``enabled`` in that case, so it cannot
        race a concurrent admin unlock into re-disabling a bot the admin just allowed to run again.
        """
        async with self._lock:
            conn = self._require()
            if not by_admin and enabled:
                async with conn.execute(
                        "UPDATE bots SET enabled = 1 WHERE bot_id = ? AND locked_by_admin = 0",
                        (int(bot_id),)) as cur:
                    return cur.rowcount == 1
            if by_admin:
                async with conn.execute(
                        "UPDATE bots SET enabled = ?, locked_by_admin = ? WHERE bot_id = ?",
                        (int(enabled), 0 if enabled else 1, int(bot_id))) as cur:
                    return cur.rowcount == 1
            async with conn.execute(
                    "UPDATE bots SET enabled = ? WHERE bot_id = ?", (int(enabled), int(bot_id))) as cur:
                return cur.rowcount == 1

    async def is_locked_by_admin(self, bot_id: int) -> bool:
        async with self._require().execute(
                "SELECT locked_by_admin FROM bots WHERE bot_id = ?", (int(bot_id),)) as cur:
            row = await cur.fetchone()
        return bool(row and row["locked_by_admin"])

    async def remove(self, bot_id: int) -> bool:
        async with self._lock:
            async with self._require().execute("DELETE FROM bots WHERE bot_id = ?", (int(bot_id),)) as cur:
                return cur.rowcount == 1
