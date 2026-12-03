"""Push warning for files expiring soon (migrations.py v8, FilesService._notify_expiring_files).

Same pattern as the existing disk-space admin alert in test_service.py: a recording hook
function, no real Telegram, no network.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from files_helpers import Clock, make_service, store_blob  # noqa: E402
from zikomedia.store import iso  # noqa: E402


async def expiring_file(svc, tenant_id: int, *, hours_until_expiry: float, name: str = "x.pdf") -> int:
    record = await store_blob(svc, tenant_id, b"x", name=name)
    expires_at = iso(svc.store.clock() + timedelta(hours=hours_until_expiry))
    await svc.for_tenant(tenant_id).set_file_expiry(record.id, expires_at, actor="t")
    return record.id


async def test_a_file_expiring_soon_triggers_one_grouped_push_to_its_owner(tmp_path: Path) -> None:
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    notified: list[tuple[int, str]] = []

    async def notify_tenant(tenant_id: int, text: str) -> None:
        notified.append((tenant_id, text))

    svc.hooks.notify_tenant = notify_tenant
    try:
        await expiring_file(svc, 101, hours_until_expiry=2, name="soon.pdf")
        await svc.cleanup_once()
        assert len(notified) == 1
        tenant_id, text = notified[0]
        assert tenant_id == 101 and "soon.pdf" in text
    finally:
        await svc.store.close()


async def test_a_file_expiring_outside_the_window_is_not_pushed(tmp_path: Path) -> None:
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    notified: list[tuple[int, str]] = []

    async def notify_tenant(tenant_id: int, text: str) -> None:
        notified.append((tenant_id, text))

    svc.hooks.notify_tenant = notify_tenant
    try:
        await expiring_file(svc, 101, hours_until_expiry=48, name="later.pdf")  # beyond 24h default
        await svc.cleanup_once()
        assert notified == []
    finally:
        await svc.store.close()


async def test_a_file_with_no_expiry_is_never_pushed(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    calls: list[tuple[int, str]] = []

    async def notify_tenant(tenant_id: int, text: str) -> None:
        calls.append((tenant_id, text))

    svc.hooks.notify_tenant = notify_tenant
    try:
        await store_blob(svc, 101, b"x", name="forever.pdf")  # default: no expiry set
        await svc.cleanup_once()
        assert calls == []
    finally:
        await svc.store.close()


async def test_a_file_is_warned_at_most_once_per_expiry(tmp_path: Path) -> None:
    """Running cleanup repeatedly while the same file remains in the window must not re-push the
    same warning every cycle (store.py::mark_expiry_notice_sent is the guard)."""
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    notified: list[tuple[int, str]] = []

    async def notify_tenant(tenant_id: int, text: str) -> None:
        notified.append((tenant_id, text))

    svc.hooks.notify_tenant = notify_tenant
    try:
        await expiring_file(svc, 101, hours_until_expiry=2, name="soon.pdf")
        await svc.cleanup_once()
        await svc.cleanup_once()
        await svc.cleanup_once()
        assert len(notified) == 1
    finally:
        await svc.store.close()


async def test_renewing_the_expiry_allows_a_new_warning_later(tmp_path: Path) -> None:
    """Regression guard for the reset in store.py::set_file_expiry: a file that was already
    warned about, then given a fresh/later expiry, must be able to warn again once IT re-enters
    the window -- not stay permanently silenced because of the earlier warning."""
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    notified: list[tuple[int, str]] = []

    async def notify_tenant(tenant_id: int, text: str) -> None:
        notified.append((tenant_id, text))

    svc.hooks.notify_tenant = notify_tenant
    try:
        file_id = await expiring_file(svc, 101, hours_until_expiry=2, name="soon.pdf")
        await svc.cleanup_once()
        assert len(notified) == 1

        # Push the expiry far out, then bring it back into the window later (simulating a renewal
        # followed by the clock advancing toward the new expiry).
        await svc.for_tenant(101).set_file_expiry(
            file_id, iso(clock.now + timedelta(hours=100)), actor="t")
        await svc.cleanup_once()
        assert len(notified) == 1  # still outside the window right now

        await svc.for_tenant(101).set_file_expiry(
            file_id, iso(clock.now + timedelta(hours=3)), actor="t")  # renewed, back in range
        await svc.cleanup_once()
        assert len(notified) == 2  # warned again after the renewal
    finally:
        await svc.store.close()


async def test_multiple_expiring_files_in_one_tenant_are_grouped_into_one_message(tmp_path: Path) -> None:
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    notified: list[tuple[int, str]] = []

    async def notify_tenant(tenant_id: int, text: str) -> None:
        notified.append((tenant_id, text))

    svc.hooks.notify_tenant = notify_tenant
    try:
        await expiring_file(svc, 101, hours_until_expiry=1, name="a.pdf")
        await expiring_file(svc, 101, hours_until_expiry=2, name="b.pdf")
        await svc.cleanup_once()
        assert len(notified) == 1  # one message, not two
        assert "a.pdf" in notified[0][1] and "b.pdf" in notified[0][1]
    finally:
        await svc.store.close()


async def test_different_tenants_get_separate_messages(tmp_path: Path) -> None:
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    notified: list[tuple[int, str]] = []

    async def notify_tenant(tenant_id: int, text: str) -> None:
        notified.append((tenant_id, text))

    svc.hooks.notify_tenant = notify_tenant
    try:
        await expiring_file(svc, 101, hours_until_expiry=1, name="a.pdf")
        await expiring_file(svc, 202, hours_until_expiry=1, name="b.pdf")
        await svc.cleanup_once()
        assert {t for t, _ in notified} == {101, 202}
    finally:
        await svc.store.close()


async def test_no_hook_means_no_crash(tmp_path: Path) -> None:
    """Without the hook wired up (e.g. the master bot has no master_bot reference yet), cleanup
    must still run -- same guarantee the existing disk-alert test already covers for that hook."""
    svc = await make_service(tmp_path)
    try:
        await store_blob(svc, 101, b"x", name="whatever.pdf")
        result = await svc.cleanup_once()
        assert isinstance(result, dict)
    finally:
        await svc.store.close()


async def test_a_failed_delivery_still_marks_the_file_as_attempted(tmp_path: Path) -> None:
    """Matches the project's existing best-effort pattern for alerts (e.g. the disk-space admin
    alert, which does not retry a failed send): a send failure (e.g. the owner blocked the bot)
    must not retry every cleanup cycle forever."""
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    attempts = 0

    async def failing_notify(_tenant_id: int, _text: str) -> None:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("the owner blocked the bot")

    svc.hooks.notify_tenant = failing_notify
    try:
        await expiring_file(svc, 101, hours_until_expiry=1, name="soon.pdf")
        await svc.cleanup_once()
        await svc.cleanup_once()
        assert attempts == 1  # not retried on the next cycle
    finally:
        await svc.store.close()
