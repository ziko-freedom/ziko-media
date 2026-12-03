"""FileStore.prune() batches its deletes (rowid IN (SELECT rowid ... LIMIT ?), looped) instead
of one unbounded DELETE per table -- a single multi-million-row DELETE would hold the global
write lock (_tx's own asyncio.Lock) for its whole duration, blocking every upload/download/panel
write in the process meanwhile.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from files_helpers import Clock, make_service  # noqa: E402


async def _insert_audit_rows(svc, count: int, *, days_old: int) -> None:
    """Writes ``count`` audit rows dated ``days_old`` days before the clock's current time,
    bypassing the 500-char-detail/field-length limits of TenantFiles.audit() since this is only
    seeding test data, not exercising that method."""
    conn = svc.store._require()  # noqa: SLF001 - direct seeding for a batching test, not real usage
    at = (svc.store.clock() - timedelta(days=days_old)).isoformat()
    await conn.executemany(
        "INSERT INTO audit (tenant_id, actor, action, target, detail, at) VALUES (0, 'test', 'seed', '', '', ?)",
        [(at,) for _ in range(count)])
    await conn.commit()


async def test_prune_deletes_old_audit_rows_across_multiple_batches(tmp_path: Path) -> None:
    """More rows than one batch (_PRUNE_BATCH_SIZE=2000): confirms the loop actually continues
    past the first batch and still deletes everything that is due, not just the first 2000."""
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    await _insert_audit_rows(svc, 4500, days_old=400)  # 2.25 batches at the real batch size
    await _insert_audit_rows(svc, 10, days_old=1)  # recent: must survive
    await svc.store.prune(audit_days=365)
    conn = svc.store._require()  # noqa: SLF001
    async with conn.execute("SELECT COUNT(*) FROM audit") as cur:
        remaining = (await cur.fetchone())[0]
    assert remaining == 10
    await svc.store.close()


async def test_prune_respects_the_retention_window_per_table(tmp_path: Path) -> None:
    """A row just inside the window must never be deleted -- batching must not change WHICH rows
    qualify, only how many DELETEs it takes to remove them."""
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    await _insert_audit_rows(svc, 5, days_old=400)  # due
    await _insert_audit_rows(svc, 5, days_old=30)  # not due
    await svc.store.prune(audit_days=365)
    conn = svc.store._require()  # noqa: SLF001
    async with conn.execute("SELECT COUNT(*) FROM audit") as cur:
        remaining = (await cur.fetchone())[0]
    assert remaining == 5
    await svc.store.close()


async def test_prune_handles_an_empty_table_without_error(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    await svc.store.prune()  # must not raise on a freshly created, empty store
    await svc.store.close()


async def test_prune_stops_once_nothing_more_is_due(tmp_path: Path) -> None:
    """A batch returning fewer rows than the batch size must end the loop for that table (not
    spin through all 500 allowed batches every time prune() runs)."""
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    await _insert_audit_rows(svc, 3, days_old=400)
    await svc.store.prune(audit_days=365)
    # A second call right after must be a no-op, not an error or a slow full sweep.
    await svc.store.prune(audit_days=365)
    conn = svc.store._require()  # noqa: SLF001
    async with conn.execute("SELECT COUNT(*) FROM audit") as cur:
        remaining = (await cur.fetchone())[0]
    assert remaining == 0
    await svc.store.close()
