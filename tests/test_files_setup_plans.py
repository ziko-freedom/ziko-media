"""Admin setup panel: card-to-card payment settings, plan management, receipt review."""
from __future__ import annotations

import socket
from datetime import UTC, datetime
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
from zikomedia.service import FilesController  # noqa: E402
from zikomedia.setup_panel import SetupCB, create_setup_router  # noqa: E402

ADMIN, STRANGER = 1, 42
_ids = iter(range(1, 100_000))


class FakeManager:
    master_bot: Any = None

    def runtime_state(self, _bot_id: int) -> str:
        return "running"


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


async def harness(tmp: Path, **env: str) -> tuple[FilesController, Dispatcher, Bot, Any]:
    ctl = make_controller(tmp, **env)
    running, error = await ctl.apply()
    assert running, error
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(create_setup_router(ctl))
    session = _build_recording_session()
    bot = Bot(token="555000:" + "B" * 35, session=session)
    return ctl, dp, bot, session


def message(user_id: int, text: str) -> Update:
    n = next(_ids)
    payload: dict[str, Any] = {
        "message_id": n, "date": int(datetime(2026, 11, 27, tzinfo=UTC).timestamp()),
        "chat": {"id": user_id, "type": "private", "first_name": "u"},
        "from": {"id": user_id, "is_bot": False, "first_name": "u"}, "text": text}
    if text.startswith("/"):
        payload["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return Update.model_validate({"update_id": n, "message": payload})


def press(user_id: int, data: str) -> Update:
    n = next(_ids)
    return Update.model_validate({"update_id": n, "callback_query": {
        "id": f"cb{n}", "from": {"id": user_id, "is_bot": False, "first_name": "u"},
        "chat_instance": "x", "data": data,
        "message": {"message_id": n, "date": 1795700000, "chat": {"id": user_id, "type": "private"},
                    "from": {"id": 555000, "is_bot": True, "first_name": "bot"}, "text": "panel"}}})


def sent_texts(session: Any) -> list[str]:
    return [p.get("text", "") for name, p in session.calls
            if name in {"SendMessage", "EditMessageText", "AnswerCallbackQuery"}]


def button_texts(session: Any) -> list[str]:
    """Text of every inline button sent so far (a receipt/plan ID only ever appears here, in the
    button label -- never in the message's own text)."""
    texts: list[str] = []
    for _name, payload in session.calls:
        markup = payload.get("reply_markup") or {}
        for row in markup.get("inline_keyboard", []):
            texts += [btn.get("text", "") for btn in row]
    return texts


async def test_a_non_admin_gets_no_response_at_all(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    await dp.feed_update(bot, message(STRANGER, "/files_setup"))
    assert session.calls == []  # the router filter drops it before any handler runs
    await ctl.close()


async def test_setting_and_clearing_the_payment_card(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="card").pack()))
    await dp.feed_update(bot, message(ADMIN, "6037-9977-1234-5678 | Admin Name"))
    assert any("ذخیره شد" in t for t in sent_texts(session))
    assert ctl.current().config.card_number == "6037-9977-1234-5678"
    assert ctl.current().config.card_holder == "Admin Name"

    await dp.feed_update(bot, press(ADMIN, SetupCB(action="card").pack()))
    await dp.feed_update(bot, message(ADMIN, "-"))
    assert any("خاموش شد" in t for t in sent_texts(session))
    assert ctl.current().config.card_number == ""
    await ctl.close()


async def test_an_invalid_card_number_disables_the_service_until_fixed(tmp_path: Path) -> None:
    """ZM_CARD_NUMBER is validated together with every other config field in FilesConfig.from_env
    (same mechanism already covered by test_files_setup.py for ZM_PUBLIC_URL): one bad field
    takes the WHOLE files feature offline with a clear reason, not just that one field."""
    ctl, dp, bot, session = await harness(tmp_path)
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="card").pack()))
    await dp.feed_update(bot, message(ADMIN, "not-a-card-number | x"))
    assert any("⚠️" in t for t in sent_texts(session))
    assert ctl.current() is None
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="card").pack()))
    await dp.feed_update(bot, message(ADMIN, "6037-0000-0000-0000"))
    assert ctl.current() is not None and ctl.current().config.card_number == "6037-0000-0000-0000"
    await ctl.close()


async def test_creating_a_plan_through_the_text_wizard(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="plan_new").pack()))
    await dp.feed_update(bot, message(ADMIN, "پلن طلایی | 150000 | 20480 | 30"))
    assert any("ساخته شد" in t for t in sent_texts(session))
    plans = await ctl.current().store.list_plans()
    assert len(plans) == 1
    plan = plans[0]
    assert (plan.name, plan.price_toman, plan.quota_mb, plan.duration_days) == ("پلن طلایی", 150_000, 20480, 30)
    await ctl.close()


async def test_plan_wizard_rejects_a_malformed_message(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="plan_new").pack()))
    await dp.feed_update(bot, message(ADMIN, "فقط دو تا | 100"))
    assert any("فرمت اشتباه" in t for t in sent_texts(session))
    await dp.feed_update(bot, message(ADMIN, "اسم | abc | 1 | 1"))
    assert any("عدد صحیح" in t for t in sent_texts(session))
    assert await ctl.current().store.list_plans() == []
    await ctl.close()


async def test_toggling_a_plan_hides_it_from_future_purchases_only(tmp_path: Path) -> None:
    ctl, dp, bot, _session = await harness(tmp_path)
    service = ctl.current()
    plan = await service.store.create_plan(name="Gold", quota_mb=1, price_toman=1, duration_days=30,
                                           actor="admin:1")
    receipt = await service.for_tenant(777000).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="p1")
    await service.store.review_receipt(receipt.id, approved=True, reviewed_by=ADMIN)

    await dp.feed_update(bot, press(ADMIN, SetupCB(action="plan_toggle", value=plan.id).pack()))
    assert (await service.store.get_plan(plan.id)).active is False
    assert await service.for_tenant(777000).current_plan() is not None  # not retroactive
    assert plan.id not in {p.id for p in await service.store.list_plans(active_only=True)}
    await ctl.close()


async def test_receipt_review_approve_notifies_the_requester(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    service = ctl.current()
    plan = await service.store.create_plan(name="Gold", quota_mb=10, price_toman=1, duration_days=30,
                                           actor="admin:1")
    receipt = await service.for_tenant(777000).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="p1")

    await dp.feed_update(bot, press(ADMIN, SetupCB(action="receipts").pack()))
    assert any(str(receipt.id) in t for t in button_texts(session))

    await dp.feed_update(bot, press(ADMIN, SetupCB(action="receipt", value=receipt.id).pack()))
    assert any(name == "SendPhoto" for name, _ in session.calls)

    await dp.feed_update(bot, press(ADMIN, SetupCB(action="receipt_approve", value=receipt.id).pack()))
    assert (await service.store.get_receipt(receipt.id)).status == "approved"
    assert await service.for_tenant(777000).current_plan() is not None
    sent_to_requester = [p.get("text", "") for name, p in session.calls
                         if name == "SendMessage" and p.get("chat_id") == 7]
    assert any("تأیید شد" in t for t in sent_to_requester)
    await ctl.close()


async def test_receipt_review_reject_does_not_activate_the_plan(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    service = ctl.current()
    plan = await service.store.create_plan(name="Gold", price_toman=1, duration_days=30, actor="admin:1")
    receipt = await service.for_tenant(777000).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="p1")
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="receipt_reject", value=receipt.id).pack()))
    assert (await service.store.get_receipt(receipt.id)).status == "rejected"
    assert await service.for_tenant(777000).current_plan() is None
    sent_to_requester = [p.get("text", "") for name, p in session.calls
                         if name == "SendMessage" and p.get("chat_id") == 7]
    assert any("رد شد" in t for t in sent_to_requester)
    await ctl.close()


async def test_reviewing_an_already_reviewed_receipt_is_refused(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    service = ctl.current()
    plan = await service.store.create_plan(name="Gold", price_toman=1, duration_days=30, actor="admin:1")
    receipt = await service.for_tenant(777000).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="p1")
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="receipt_approve", value=receipt.id).pack()))
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="receipt_approve", value=receipt.id).pack()))
    assert any("قبلاً بررسی شده" in t for t in sent_texts(session))
    await ctl.close()

async def test_receipts_list_is_empty_when_nothing_is_pending(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="receipts").pack()))
    assert any("وجود ندارد" in t for t in sent_texts(session))
    await ctl.close()


async def test_setting_plan_limits_through_the_panel(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    service = ctl.current()
    plan = await service.store.create_plan(name="Gold", price_toman=1, duration_days=0, actor="admin:1")

    await dp.feed_update(bot, press(ADMIN, SetupCB(action="plan_limits", value=plan.id).pack()))
    await dp.feed_update(bot, message(ADMIN, "500 | 50"))
    assert any("ذخیره شد" in t for t in sent_texts(session))
    updated = await service.store.get_plan(plan.id)
    assert updated.max_file_mb == 500 and updated.per_user_quota_mb == 50
    await ctl.close()


async def test_plan_limits_rejects_a_malformed_message(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    service = ctl.current()
    plan = await service.store.create_plan(name="Gold", price_toman=1, duration_days=0, actor="admin:1")
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="plan_limits", value=plan.id).pack()))
    await dp.feed_update(bot, message(ADMIN, "abc | 1"))
    assert any("دو عدد صحیح" in t for t in sent_texts(session))
    unchanged = await service.store.get_plan(plan.id)
    assert unchanged.max_file_mb == 0 and unchanged.per_user_quota_mb == 0
    await ctl.close()


async def test_plans_view_shows_limits_only_when_set(tmp_path: Path) -> None:
    ctl, dp, bot, session = await harness(tmp_path)
    service = ctl.current()
    await service.store.create_plan(name="Plain", price_toman=1, duration_days=0, actor="admin:1")
    await service.store.create_plan(name="Capped", max_file_mb=500, price_toman=1, duration_days=0,
                                    actor="admin:1")
    await dp.feed_update(bot, press(ADMIN, SetupCB(action="plans").pack()))
    texts = sent_texts(session)
    full_text = "\n".join(texts)
    lines_by_plan = {line.split("<b>", 1)[1].split("</b>", 1)[0] if "<b>" in line else "": line
                     for line in full_text.splitlines()}
    plain_line = next((v for k, v in lines_by_plan.items() if k == "Plain"), "")
    assert "سقف هر فایل" not in plain_line  # no limits set: the extra line is omitted entirely
    assert "سقف هر فایل" in full_text and "500" in full_text  # Capped's limit is shown somewhere
    await ctl.close()
