"""1.7.0: link management, abuse reports and bans inside Telegram (no web panel needed).

Every handler re-checks authorisation itself: these tests send FORGED callbacks (a stranger,
another uploader, another tenant, a link of another file) and check that nothing changed.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("aiogram")
pytest.importorskip("aiosqlite")

from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402

from conftest import _build_recording_session  # noqa: E402
from files_helpers import make_service, store_blob  # noqa: E402
from test_files_bot import TOKEN, press, update  # noqa: E402
from zikomedia.bot import LinkCB, ReportCB  # noqa: E402

OWNER, STRANGER, UPLOADER = 7, 8, 9
TENANT, OTHER = 101, 202


async def harness(tmp: Path, policy: str = "owner") -> tuple[Any, Dispatcher, Bot, Any]:
    svc = await make_service(tmp)
    await svc.for_tenant(TENANT).update_settings("t", upload_policy=policy)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(svc.create_router(tenant_id=TENANT, owner_ids=frozenset({OWNER})))
    session = _build_recording_session()
    return svc, dp, Bot(token=TOKEN, session=session), session


def texts(session: Any, *names: str) -> list[str]:
    names = names or ("SendMessage", "EditMessageText")
    return [p.get("text", "") for n, p in session.calls if n in names]


async def _links(svc: Any, file_id: int, tenant: int = TENANT) -> list[Any]:
    return [link for link, _ in await svc.for_tenant(tenant).list_links(file_id=file_id)]


async def test_owner_creates_links_with_expiry_and_download_limit(tmp_path: Path) -> None:
    svc, dp, bot, session = await harness(tmp_path)
    try:
        rec = await store_blob(svc, TENANT, b"x" * 50, name="a.pdf", uploader=OWNER)
        await dp.feed_update(bot, press(OWNER, LinkCB(action="menu", file_id=rec.id).pack()))
        assert any("یک گزینه" in t for t in texts(session))
        await dp.feed_update(bot, press(OWNER, LinkCB(action="mk", file_id=rec.id, days=7).pack()))
        await dp.feed_update(bot, press(OWNER, LinkCB(action="mk", file_id=rec.id, limit=10).pack()))
        links = await _links(svc, rec.id)
        assert any(link.expires_at for link in links)
        assert any(link.max_downloads == 10 for link in links)
    finally:
        await svc.store.close()


async def test_forged_preset_values_are_ignored(tmp_path: Path) -> None:
    svc, dp, bot, _session = await harness(tmp_path)
    try:
        rec = await store_blob(svc, TENANT, b"x" * 50, name="a.pdf", uploader=OWNER)
        await dp.feed_update(bot, press(OWNER, LinkCB(action="mk", file_id=rec.id, days=99999, limit=5).pack()))
        links = await _links(svc, rec.id)
        assert len(links) == 1 and links[0].max_downloads is None and links[0].expires_at is None
    finally:
        await svc.store.close()


async def test_a_stranger_cannot_manage_someone_elses_file(tmp_path: Path) -> None:
    svc, dp, bot, session = await harness(tmp_path, policy="everyone")
    try:
        rec = await store_blob(svc, TENANT, b"x" * 50, name="a.pdf", uploader=UPLOADER)
        await dp.feed_update(bot, press(STRANGER, LinkCB(action="mk", file_id=rec.id, days=7).pack()))
        await dp.feed_update(bot, press(STRANGER, LinkCB(action="menu", file_id=rec.id).pack()))
        assert await _links(svc, rec.id) == []
        assert not any("یک گزینه" in t for t in texts(session))
    finally:
        await svc.store.close()


async def test_file_expiry_is_owner_only(tmp_path: Path) -> None:
    svc, dp, bot, _session = await harness(tmp_path, policy="everyone")
    try:
        rec = await store_blob(svc, TENANT, b"x" * 50, name="a.pdf", uploader=UPLOADER)
        await dp.feed_update(bot, press(UPLOADER, LinkCB(action="exp", file_id=rec.id, days=7).pack()))
        assert (await svc.for_tenant(TENANT).get_file(rec.id)).expires_at == rec.expires_at
        await dp.feed_update(bot, press(OWNER, LinkCB(action="exp", file_id=rec.id, days=7).pack()))
        assert (await svc.for_tenant(TENANT).get_file(rec.id)).expires_at is not None
    finally:
        await svc.store.close()


async def test_password_link_and_the_password_message_is_deleted(tmp_path: Path) -> None:
    svc, dp, bot, session = await harness(tmp_path)
    try:
        rec = await store_blob(svc, TENANT, b"x" * 50, name="a.pdf", uploader=OWNER)
        await dp.feed_update(bot, press(OWNER, LinkCB(action="pw", file_id=rec.id).pack()))
        await dp.feed_update(bot, update(OWNER, text="s3cret-pass"))
        links = await _links(svc, rec.id)
        assert len(links) == 1 and links[0].has_password
        assert any(n == "DeleteMessage" for n, _ in session.calls)
        assert not any("s3cret-pass" in t for t in texts(session))
    finally:
        await svc.store.close()


async def test_too_short_password_creates_no_link(tmp_path: Path) -> None:
    svc, dp, bot, _session = await harness(tmp_path)
    try:
        rec = await store_blob(svc, TENANT, b"x" * 50, name="a.pdf", uploader=OWNER)
        await dp.feed_update(bot, press(OWNER, LinkCB(action="pw", file_id=rec.id).pack()))
        await dp.feed_update(bot, update(OWNER, text="ab"))
        assert await _links(svc, rec.id) == []
    finally:
        await svc.store.close()


async def test_revoke_only_a_link_of_the_same_file(tmp_path: Path) -> None:
    svc, dp, bot, _session = await harness(tmp_path)
    try:
        files = svc.for_tenant(TENANT)
        a = await store_blob(svc, TENANT, b"a" * 50, name="a.pdf", uploader=OWNER, unique="A")
        b = await store_blob(svc, TENANT, b"b" * 50, name="b.pdf", uploader=OWNER, unique="B")
        link_a, _ = await files.create_link(a.id, created_by=OWNER)
        link_b, _ = await files.create_link(b.id, created_by=OWNER)
        # forged: file a's menu, link of file b
        await dp.feed_update(bot, press(OWNER, LinkCB(action="rv", file_id=a.id, link_id=link_b.id).pack()))
        assert (await files.get_link(link_b.id)).revoked_at is None
        await dp.feed_update(bot, press(OWNER, LinkCB(action="rv", file_id=a.id, link_id=link_a.id).pack()))
        assert (await files.get_link(link_a.id)).revoked_at is not None
    finally:
        await svc.store.close()


async def _report(svc: Any, tenant: int, owner: int = OWNER) -> tuple[Any, Any]:
    rec = await store_blob(svc, tenant, b"r" * 50, name="bad.pdf", uploader=owner, unique=f"R{tenant}")
    link, _ = await svc.for_tenant(tenant).create_link(rec.id, created_by=owner)
    report = await svc.store.file_report(tenant_id=tenant, file_id=rec.id, link_id=link.id,
                                         reason="spam", reporter_client="c1")
    return rec, report


async def test_reports_list_and_dismiss_by_owner(tmp_path: Path) -> None:
    svc, dp, bot, session = await harness(tmp_path)
    try:
        _rec, report = await _report(svc, TENANT)
        await dp.feed_update(bot, update(OWNER, text="/reports"))
        assert any("گزارش‌های در انتظار" in t for t in texts(session))
        await dp.feed_update(bot, press(OWNER, ReportCB(action="dismiss", report_id=report.id).pack()))
        assert (await svc.store.get_report(report.id)).status == "dismissed"
    finally:
        await svc.store.close()


async def test_a_stranger_cannot_act_on_reports(tmp_path: Path) -> None:
    svc, dp, bot, session = await harness(tmp_path, policy="everyone")
    try:
        rec, report = await _report(svc, TENANT)
        await dp.feed_update(bot, update(STRANGER, text="/reports"))
        assert not any("گزارش‌های در انتظار" in t for t in texts(session))
        for action in ("resolve", "dismiss", "delete_file", "disable_link", "release"):
            await dp.feed_update(bot, press(STRANGER, ReportCB(action=action, report_id=report.id).pack()))
        assert (await svc.store.get_report(report.id)).status == "pending"
        assert await svc.for_tenant(TENANT).get_file(rec.id) is not None
    finally:
        await svc.store.close()


async def test_reports_of_another_tenant_are_untouchable(tmp_path: Path) -> None:
    svc, dp, bot, session = await harness(tmp_path)
    try:
        _rec, foreign = await _report(svc, OTHER, owner=55)
        await dp.feed_update(bot, update(OWNER, text="/reports"))
        assert any("هیچ گزارش" in t for t in texts(session))
        await dp.feed_update(bot, press(OWNER, ReportCB(action="delete_file", report_id=foreign.id).pack()))
        await dp.feed_update(bot, press(OWNER, ReportCB(action="resolve", report_id=foreign.id).pack()))
        assert (await svc.store.get_report(foreign.id)).status == "pending"
    finally:
        await svc.store.close()


async def test_release_lifts_a_hold_and_dismisses_its_reports(tmp_path: Path) -> None:
    svc, dp, bot, _session = await harness(tmp_path)
    try:
        rec, report = await _report(svc, TENANT)
        assert await svc.for_tenant(TENANT).hold_file(rec.id, actor="test")
        await dp.feed_update(bot, press(OWNER, ReportCB(action="release", report_id=report.id).pack()))
        assert (await svc.for_tenant(TENANT).get_file(rec.id)).held_at is None
        assert (await svc.store.get_report(report.id)).status == "dismissed"
    finally:
        await svc.store.close()


async def test_disable_link_from_a_report(tmp_path: Path) -> None:
    svc, dp, bot, _session = await harness(tmp_path)
    try:
        _rec, report = await _report(svc, TENANT)
        await dp.feed_update(bot, press(OWNER, ReportCB(action="disable_link", report_id=report.id).pack()))
        assert (await svc.for_tenant(TENANT).get_link(report.link_id)).revoked_at is not None
        assert (await svc.store.get_report(report.id)).status == "resolved"
    finally:
        await svc.store.close()


async def test_ban_and_unban_by_owner_only(tmp_path: Path) -> None:
    svc, dp, bot, _session = await harness(tmp_path, policy="everyone")
    try:
        files = svc.for_tenant(TENANT)
        await dp.feed_update(bot, update(STRANGER, text=f"/ban {UPLOADER}"))
        assert not await files.is_banned(UPLOADER)
        await dp.feed_update(bot, update(OWNER, text=f"/ban {UPLOADER}"))
        assert await files.is_banned(UPLOADER)
        await dp.feed_update(bot, update(OWNER, text=f"/ban {OWNER}"))
        assert not await files.is_banned(OWNER)
        await dp.feed_update(bot, update(OWNER, text=f"/unban {UPLOADER}"))
        assert not await files.is_banned(UPLOADER)
    finally:
        await svc.store.close()


def test_report_threshold_matches_the_web_panel() -> None:
    pytest.importorskip("aiohttp")
    from zikomedia import moderation, web
    assert moderation.REPORT_AUTO_HIDE_THRESHOLD == web.REPORT_AUTO_HIDE_THRESHOLD


def test_callback_data_fits_telegrams_64_byte_limit() -> None:
    big = 2**31
    for data in (LinkCB(action="links", file_id=big, days=30, limit=100, link_id=big).pack(),
                 ReportCB(action="disable_link", report_id=big, page=999).pack()):
        assert len(data.encode()) <= 64, data
