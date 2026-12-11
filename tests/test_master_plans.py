"""Master bot plan upgrade flow: plan menu, card-to-card receipt, admin review (no network)."""
from __future__ import annotations

import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("aiogram")
pytest.importorskip("aiosqlite")

from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import Update  # noqa: E402

from conftest import _build_recording_session  # noqa: E402
from zikomedia.master import Identity, PlanCB, create_master_router  # noqa: E402
from zikomedia.registry import BotRegistry  # noqa: E402
from zikomedia.service import FilesController  # noqa: E402

MASTER_ID = 555000
OWNER, STRANGER, ADMIN = 7, 8, 1
BOT_ID = 777000
TOKEN = "777000:" + "A" * 35
_ids = iter(range(1, 100_000))


class FakeManager:
    master_bot: Any = None  # the receipt-notify hook checks this; None means "do not try to send"

    def __init__(self) -> None:
        self.started: list[int] = []

    def runtime_state(self, _bot_id: int) -> str:
        return "running"

    async def restart_tenant(self, bot_id: int) -> None:
        self.started.append(bot_id)

    async def stop_tenant(self, _bot_id: int) -> None:
        return None


def press(user_id: int, data: str) -> Update:
    n = next(_ids)
    return Update.model_validate({"update_id": n, "callback_query": {
        "id": f"cb{n}", "from": {"id": user_id, "is_bot": False, "first_name": "u"},
        "chat_instance": "x", "data": data,
        "message": {"message_id": n, "date": 1795700000, "chat": {"id": user_id, "type": "private"},
                    "from": {"id": MASTER_ID, "is_bot": True, "first_name": "bot"}, "text": "card"}}})


def photo_message(user_id: int) -> Update:
    n = next(_ids)
    return Update.model_validate({"update_id": n, "message": {
        "message_id": n, "date": 1795700000, "chat": {"id": user_id, "type": "private", "first_name": "u"},
        "from": {"id": user_id, "is_bot": False, "first_name": "u"},
        "photo": [{"file_id": "receipt-photo-1", "file_unique_id": "ru1", "width": 90, "height": 90}]}})


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_controller(tmp: Path, **env: str) -> FilesController:
    settings = SimpleNamespace(database_path=tmp / "ziko.sqlite3", admin_ids=frozenset({ADMIN}))
    registry_stub = SimpleNamespace(list_tenants=None, set_tenant_enabled=None)
    environ = {"ZM_ENABLED": "1", "ZM_PUBLIC_URL": "https://files.example.com",
              "ZM_BIND": f"127.0.0.1:{free_port()}", **env}
    return FilesController(settings=settings, registry=registry_stub, manager=FakeManager(), environ=environ)


async def harness(tmp: Path, **env: str) -> tuple[FilesController, BotRegistry, Dispatcher, Bot, Any]:
    ctl = make_controller(tmp, **env)
    running, error = await ctl.apply()
    assert running, error
    registry = BotRegistry(tmp / "bots.sqlite3", tmp / "bot-tokens.key", max_per_user=5)
    await registry.initialize()
    await registry.add(user_id=OWNER, bot_id=BOT_ID, username="files_bot", token=TOKEN)
    manager = FakeManager()
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(create_master_router(
        registry=registry, manager=manager, controller=ctl, admin_ids=frozenset({ADMIN}),
        master_bot_id=MASTER_ID, probe=lambda _t: Identity(BOT_ID, "files_bot", True)))
    session = _build_recording_session()
    bot = Bot(token="555000:" + "B" * 35, session=session)
    return ctl, registry, dp, bot, session


def sent_texts(session: Any) -> list[str]:
    return [p.get("text", "") for name, p in session.calls
            if name in {"SendMessage", "EditMessageText", "AnswerCallbackQuery"}]


def button_texts(session: Any) -> list[str]:
    """Text of every inline button sent so far (a plan's name/price only ever appears here, in
    the button label -- never in the message's own text)."""
    texts: list[str] = []
    for _name, payload in session.calls:
        markup = payload.get("reply_markup") or {}
        for row in markup.get("inline_keyboard", []):
            texts += [btn.get("text", "") for btn in row]
    return texts


async def test_plan_menu_without_a_configured_card_tells_the_owner_so(tmp_path: Path) -> None:
    ctl, registry, dp, bot, session = await harness(tmp_path)  # no ZM_CARD_NUMBER
    await dp.feed_update(bot, press(OWNER, PlanCB(action="plans", bot_id=BOT_ID).pack()))
    assert any("کارتبهکارت" in t and "تنظیم نکرده" in t for t in sent_texts(session))
    await registry.close()
    await ctl.close()


async def test_submitting_the_same_receipt_photo_twice_is_detectable_afterwards(tmp_path: Path) -> None:
    """Exercises master.py::receive_receipt's real code path end to end: both submissions must
    store the SAME photo_unique_id (photo_message() always sends file_unique_id="ru1"), so
    FileStore.find_receipts_by_photo links them -- this is what lets a reviewing admin be warned,
    without the router needing to block or reject either submission itself."""
    ctl, registry, dp, bot, session = await harness(
        tmp_path, ZM_ENABLE_MANUAL_PAYMENT="1", ZM_CARD_NUMBER="6037-0000-0000-0000", ZM_CARD_HOLDER="Admin")
    service = ctl.current()
    assert service is not None
    plan = await service.store.create_plan(name="Gold", quota_mb=1024, price_toman=50_000,
                                            duration_days=30, actor="admin:1")

    await dp.feed_update(bot, press(OWNER, PlanCB(action="pick", bot_id=BOT_ID, plan_id=plan.id).pack()))
    await dp.feed_update(bot, photo_message(OWNER))
    await dp.feed_update(bot, press(OWNER, PlanCB(action="pick", bot_id=BOT_ID, plan_id=plan.id).pack()))
    await dp.feed_update(bot, photo_message(OWNER))  # same underlying photo, submitted again

    pending = await service.store.list_pending_receipts()
    assert len(pending) == 2
    assert pending[0].photo_unique_id == pending[1].photo_unique_id == "ru1"
    duplicates = await service.store.find_receipts_by_photo(pending[0].photo_unique_id,
                                                             exclude_id=pending[0].id)
    assert len(duplicates) == 1 and duplicates[0].id == pending[1].id

    await registry.close()
    await ctl.close()


async def test_receive_receipt_still_succeeds_when_the_photo_cannot_be_downloaded_for_hashing(
        tmp_path: Path) -> None:
    """The SHA-256 content-hash step (finding #6 of the 1.6.0 review, master.py::receive_receipt)
    is best-effort: this test's stub Bot session cannot actually serve file content, so the
    download must fail internally and get caught -- the receipt is still recorded successfully,
    exactly like a receipt submitted before this feature existed, just with photo_sha256=None."""
    ctl, registry, dp, bot, session = await harness(
        tmp_path, ZM_ENABLE_MANUAL_PAYMENT="1", ZM_CARD_NUMBER="6037-0000-0000-0000", ZM_CARD_HOLDER="Admin")
    service = ctl.current()
    assert service is not None
    plan = await service.store.create_plan(name="Gold", quota_mb=1024, price_toman=50_000,
                                            duration_days=30, actor="admin:1")
    await dp.feed_update(bot, press(OWNER, PlanCB(action="pick", bot_id=BOT_ID, plan_id=plan.id).pack()))
    await dp.feed_update(bot, photo_message(OWNER))
    assert any("ثبت شد" in t for t in sent_texts(session))  # still succeeds despite the failed download
    pending = await service.store.list_pending_receipts()
    assert len(pending) == 1 and pending[0].photo_sha256 is None
    await registry.close()
    await ctl.close()


async def test_full_upgrade_flow_activates_the_plan_on_approval(tmp_path: Path) -> None:
    ctl, registry, dp, bot, session = await harness(
        tmp_path, ZM_ENABLE_MANUAL_PAYMENT="1", ZM_CARD_NUMBER="6037-0000-0000-0000", ZM_CARD_HOLDER="Admin")
    service = ctl.current()
    assert service is not None
    plan = await service.store.create_plan(name="Gold", quota_mb=1024, price_toman=50_000,
                                           duration_days=30, actor="admin:1")

    await dp.feed_update(bot, press(OWNER, PlanCB(action="plans", bot_id=BOT_ID).pack()))
    assert any(plan.name in t for t in button_texts(session))

    await dp.feed_update(bot, press(OWNER, PlanCB(action="pick", bot_id=BOT_ID, plan_id=plan.id).pack()))
    assert any("6037-0000-0000-0000" in t for t in sent_texts(session))

    await dp.feed_update(bot, photo_message(OWNER))
    assert any("ثبت شد" in t for t in sent_texts(session))

    pending = await service.store.list_pending_receipts()
    assert len(pending) == 1
    assert pending[0].tenant_id == BOT_ID and pending[0].requested_by == OWNER
    assert pending[0].photo_file_id == "receipt-photo-1"

    result = await service.store.review_receipt(pending[0].id, approved=True, reviewed_by=ADMIN)
    assert result is not None and result.status == "approved"

    current = await service.for_tenant(BOT_ID).current_plan()
    assert current is not None and current[0].id == plan.id

    await registry.close()
    await ctl.close()


async def test_rejecting_a_receipt_does_not_activate_the_plan(tmp_path: Path) -> None:
    ctl, registry, dp, bot, _session = await harness(
        tmp_path, ZM_ENABLE_MANUAL_PAYMENT="1", ZM_CARD_NUMBER="6037-0000-0000-0000")
    service = ctl.current()
    plan = await service.store.create_plan(name="Gold", quota_mb=1024, price_toman=50_000,
                                           duration_days=30, actor="admin:1")
    await dp.feed_update(bot, press(OWNER, PlanCB(action="pick", bot_id=BOT_ID, plan_id=plan.id).pack()))
    await dp.feed_update(bot, photo_message(OWNER))
    pending = await service.store.list_pending_receipts()
    assert len(pending) == 1
    result = await service.store.review_receipt(pending[0].id, approved=False, reviewed_by=ADMIN)
    assert result is not None and result.status == "rejected"
    assert await service.for_tenant(BOT_ID).current_plan() is None
    await registry.close()
    await ctl.close()


async def test_a_stranger_cannot_upgrade_someone_elses_bot(tmp_path: Path) -> None:
    ctl, registry, dp, bot, session = await harness(
        tmp_path, ZM_ENABLE_MANUAL_PAYMENT="1", ZM_CARD_NUMBER="6037-0000-0000-0000")
    await dp.feed_update(bot, press(STRANGER, PlanCB(action="plans", bot_id=BOT_ID).pack()))
    assert any("پیدا نشد" in t for t in sent_texts(session))
    service = ctl.current()
    assert await service.store.list_pending_receipts() == []
    await registry.close()
    await ctl.close()


async def test_picking_an_inactive_plan_is_refused(tmp_path: Path) -> None:
    ctl, registry, dp, bot, session = await harness(
        tmp_path, ZM_ENABLE_MANUAL_PAYMENT="1", ZM_CARD_NUMBER="6037-0000-0000-0000")
    service = ctl.current()
    plan = await service.store.create_plan(name="Gold", price_toman=1, duration_days=30, actor="admin:1")
    await service.store.set_plan_active(plan.id, False, actor="admin:1")
    await dp.feed_update(bot, press(OWNER, PlanCB(action="pick", bot_id=BOT_ID, plan_id=plan.id).pack()))
    assert any("در دسترس نیست" in t for t in sent_texts(session))
    assert await service.store.list_pending_receipts() == []
    await registry.close()
    await ctl.close()


async def test_a_non_photo_message_is_rejected_while_waiting_for_a_receipt(tmp_path: Path) -> None:
    ctl, registry, dp, bot, session = await harness(
        tmp_path, ZM_ENABLE_MANUAL_PAYMENT="1", ZM_CARD_NUMBER="6037-0000-0000-0000")
    service = ctl.current()
    plan = await service.store.create_plan(name="Gold", price_toman=1, duration_days=30, actor="admin:1")
    await dp.feed_update(bot, press(OWNER, PlanCB(action="pick", bot_id=BOT_ID, plan_id=plan.id).pack()))
    from datetime import UTC, datetime
    n = next(_ids)
    text_update = Update.model_validate({"update_id": n, "message": {
        "message_id": n, "date": int(datetime(2026, 11, 27, tzinfo=UTC).timestamp()),
        "chat": {"id": OWNER, "type": "private", "first_name": "u"},
        "from": {"id": OWNER, "is_bot": False, "first_name": "u"}, "text": "not a photo"}})
    await dp.feed_update(bot, text_update)
    assert any("فقط عکس رسید" in t for t in sent_texts(session))
    assert await service.store.list_pending_receipts() == []
    await registry.close()
    await ctl.close()
