"""L-01 / L-02 (1.6.5-a stage C): startup failures must not leave database connections behind.

aiosqlite's worker thread is non-daemon (measured in CI, stage A), so a connection that a failed
startup forgets keeps the whole process alive. These tests check the objects directly instead of
relying on the zm_resources teardown cleanup, which would otherwise hide such a leak.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from zikomedia.migrations import LATEST  # noqa: E402
from zikomedia.registry import BotRegistry  # noqa: E402
from zikomedia.store import FileStore  # noqa: E402


async def test_a_refused_newer_schema_leaves_no_connection_open(tmp_path: Path) -> None:
    path = tmp_path / "files.sqlite3"
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA user_version={LATEST + 1}")
    db.close()
    store = FileStore(path)
    with pytest.raises(Exception, match="newer than this release"):
        await store.initialize()
    assert store._conn is None and store._read_conn is None  # noqa: SLF001
    await store.close()  # still safe to call afterwards


async def test_a_corrupt_files_database_leaves_no_connection_open(tmp_path: Path) -> None:
    path = tmp_path / "files.sqlite3"
    path.write_bytes(b"this is not a sqlite database at all" * 200)
    store = FileStore(path)
    with pytest.raises(Exception):  # noqa: B017 - sqlite raises DatabaseError; exact type is not the point
        await store.initialize()
    assert store._conn is None and store._read_conn is None  # noqa: SLF001


async def test_a_corrupt_bot_registry_leaves_no_connection_open(tmp_path: Path) -> None:
    path = tmp_path / "bots.sqlite3"
    path.write_bytes(b"this is not a sqlite database at all" * 200)
    registry = BotRegistry(path, tmp_path / "bot-tokens.key")
    with pytest.raises(Exception):  # noqa: B017
        await registry.initialize()
    assert registry._conn is None  # noqa: SLF001


async def test_a_successful_open_still_works_after_the_change(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "files.sqlite3")
    await store.initialize()
    try:
        assert store._conn is not None and store._read_conn is not None  # noqa: SLF001
        assert await store.schema_version() == LATEST
    finally:
        await store.close()
    assert store._conn is None and store._read_conn is None  # noqa: SLF001


async def test_the_controller_closes_a_service_whose_start_fails_for_any_reason(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """L-02: only OSError used to close the half-started service; anything else leaked it."""
    from test_files_setup import controller

    from zikomedia import runtime_config
    from zikomedia.service import FilesService

    runtime_config.save(tmp_path, {"ZM_ENABLED": "1", "ZM_PUBLIC_URL": "https://files.example.com"})
    started: list[FilesService] = []

    async def failing_start(self: FilesService) -> None:
        await self.initialize()  # opens the real database connections first
        started.append(self)
        raise RuntimeError("injected start failure")

    monkeypatch.setattr(FilesService, "start", failing_start)
    ctl = controller(tmp_path)
    with pytest.raises(RuntimeError, match="injected start failure"):
        await ctl.apply()
    assert len(started) == 1
    store = started[0].store
    assert store._conn is None and store._read_conn is None  # noqa: SLF001
    assert ctl.current() is None
