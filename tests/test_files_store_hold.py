"""Reversible "on hold" state for reported files (F-02 of the 1.6.1 audit)."""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from files_helpers import make_service, store_blob  # noqa: E402


async def test_hold_and_release_change_link_state_without_touching_links(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    tenant = svc.for_tenant(101)
    file = await store_blob(svc, 101, b"x" * 100, name="a.pdf")
    link, token = await tenant.create_link(file.id, created_by=7)
    assert (await svc.store.resolve_link(token)).state == "ok"
    assert await tenant.hold_file(file.id, actor="system:auto_hold")
    assert (await svc.store.resolve_link(token)).state == "held"
    assert (await tenant.get_link(link.id)).revoked_at is None
    assert await tenant.release_file(file.id, actor="owner:7")
    assert not await tenant.release_file(file.id, actor="owner:7")  # nothing left to release
    assert (await svc.store.resolve_link(token)).state == "ok"
    await svc.store.close()


async def test_another_tenant_cannot_hold_a_file(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    file = await store_blob(svc, 101, b"x" * 100, name="a.pdf")
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7)
    assert not await svc.for_tenant(202).hold_file(file.id, actor="owner:9")
    assert (await svc.store.resolve_link(token)).state == "ok"
    await svc.store.close()


async def test_distinct_reporters_are_counted_once_each(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    file = await store_blob(svc, 101, b"x" * 100, name="a.pdf")
    link, _token = await svc.for_tenant(101).create_link(file.id, created_by=7)
    for client in ("a", "a", "a", "b"):
        await svc.store.file_report(tenant_id=101, file_id=file.id, link_id=link.id,
                                    reason="spam", reporter_client=client)
    assert await svc.store.count_pending_reporters(tenant_id=101, file_id=file.id) == 2
    assert await svc.store.dismiss_pending_reports_for_file(tenant_id=101, file_id=file.id, resolved_by=7) == 4
    assert await svc.store.count_pending_reporters(tenant_id=101, file_id=file.id) == 0
    await svc.store.close()
