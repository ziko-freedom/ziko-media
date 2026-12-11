"""Self-test of the B-05 leak measurement in conftest.py (1.6.5-a, stage A)."""
from __future__ import annotations

from pathlib import Path

import pytest

aiosqlite = pytest.importorskip("aiosqlite")


async def test_the_leak_counter_sees_a_connection_open_and_then_closed(tmp_path: Path) -> None:
    state = getattr(aiosqlite.connect, "zm_leak_state", None)
    assert state is not None and state["enabled"], "the conftest measurement is not installed"
    conn = await aiosqlite.connect(str(tmp_path / "probe.sqlite3"))
    entry = state["conns"].get(id(conn))
    try:
        assert entry is not None and entry["closed"] is False
        assert entry["target"] == "probe.sqlite3"
        assert "test_leak_measurement.py" in entry["site"]
        assert entry["test"].endswith("test_the_leak_counter_sees_a_connection_open_and_then_closed")
    finally:
        await conn.close()
    assert entry["closed"] is True
