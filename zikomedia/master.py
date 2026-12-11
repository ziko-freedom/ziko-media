"""Master bot: menu, connecting a child bot step by step, managing one's own bots."""
from __future__ import annotations

import hashlib
import html
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from zikomedia import i18n
from zikomedia.bot import MEDIA, human_size
from zikomedia.ratelimit import SlidingWindow
from zikomedia.registry import BotTaken, LimitReached
from zikomedia.retry import retry_telegram
from zikomedia.settings import BOT_TOKEN_RE
from zikomedia.setup_panel import HOME_CB
from zikomedia.store import NotFound

logger = logging.getLogger("zikomedia.master")

# WELCOME, CONNECT_HELP and HELP are no longer module constants: these three pre-connect screens
# (shown before a specific child bot is picked) now follow the platform-wide language an admin
# chooses (zikomedia.i18n: "master.welcome" / "master.connect_help" / "master.help"), via the
# platform_lang() helper inside create_master_router. The fa text is unchanged byte-for-byte.
# STATE_LABEL is no longer a fixed dict: a bot's runtime state label (running/starting/backoff/
# token_revoked) now follows the same platform-wide language via state_label() below.
_STATE_KEYS = frozenset({"running", "starting", "backoff", "token_revoked", "stopped"})


def state_label(key: str, lang: str) -> str:
    return i18n.t(f"master.state.{key}", lang) if key in _STATE_KEYS else "⚪️"


@dataclass(frozen=True, slots=True)
class Identity:
    id: int
    username: str
    is_bot: bool


ProbeResult = Identity | str  # Identity, or "invalid" | "rejected" | "network"


async def probe_token(token: str, factory: Any = None) -> ProbeResult:
    """Asks Telegram who owns ``token`` (getMe) without keeping the client."""
    from aiogram.utils.token import TokenValidationError
    try:
        bot = factory.bot(token) if factory is not None else Bot(token=token)
    except TokenValidationError:
        return "invalid"
    try:
        # A short retry: a brief network blip on this server must not immediately tell the user
        # their token was rejected and make them resend it for no reason.
        me = await retry_telegram(bot.get_me, attempts=3, base_delay=1.0)
    except TelegramUnauthorizedError:
        return "rejected"
    except Exception as exc:  # still failing after retries; the token is never logged
        # Only the exception's class name is logged (never str(exc)): aiogram/aiohttp error
        # messages can embed the request URL, which contains the bot token.
        logger.warning("probe_token failed after retries: %s", type(exc).__name__)
        return "network"
    finally:
        await bot.session.close()
    return Identity(me.id, me.username or "", bool(me.is_bot))


class Connect(StatesGroup):
    token = State()


class ReceiptUpload(StatesGroup):
    """Waiting for the owner to send a card-to-card payment receipt photo after picking a plan."""
    photo = State()


class MenuCB(CallbackData, prefix="zm"):
    action: str  # home | connect | mine | toggle | ask_rm | rm | help
    bot_id: int = 0


def btn(text: str, action: str, bot_id: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=MenuCB(action=action, bot_id=bot_id).pack())


class PlanCB(CallbackData, prefix="zmp"):
    """Plan upgrade flow, kept separate from MenuCB because it carries a second ID (plan_id)."""
    action: str  # plans | pick
    bot_id: int = 0
    plan_id: int = 0


class LangCB(CallbackData, prefix="zml"):
    """Switches a bot's user-facing message language (zikomedia/i18n.py)."""
    bot_id: int = 0
    to: str = "fa"


class PlatformLangCB(CallbackData, prefix="zmpl"):
    """Switches the platform-wide language of the master bot's own pre-connect screens
    (welcome/connect/help), admin-only. Separate from LangCB: that one is a single tenant's
    (child bot's) own settings.language in the files store, this one has no tenant and is
    persisted by zikomedia.i18n.save_platform_language instead."""
    to: str = "fa"


def create_master_router(
    *, registry: Any, manager: Any, controller: Any, admin_ids: frozenset[int], master_bot_id: int,
    probe: Callable[[str], Awaitable[ProbeResult]] = probe_token,
    data_dir: Path | None = None,
) -> Router:
    router = Router(name="master")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    # Bounds how fast ANY one user can submit candidate tokens. Without this, someone who has a
    # leaked bot token (or is just guessing at scale) could script many rapid attempts to claim
    # it before its real owner connects it themselves -- BotTaken only protects whoever gets
    # there first, so the submission rate itself needs a limit too.
    connect_limiter = SlidingWindow(5, window=600)

    def platform_lang() -> str:
        """The admin-chosen language for the pre-connect screens (welcome/connect/help); falls
        back to Persian when no data directory was given (e.g. in a test harness)."""
        return i18n.load_platform_language(data_dir) if data_dir is not None else i18n.DEFAULT_LANGUAGE

    def menu(user_id: int, lang: str = i18n.DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
        rows = [[btn(i18n.t("master.btn_connect", lang), "connect")],
                [btn(i18n.t("master.btn_mine", lang), "mine"), btn(i18n.t("master.btn_help", lang), "help")]]
        if user_id in admin_ids:
            rows.append([InlineKeyboardButton(text=i18n.t("master.btn_admin_files", lang), callback_data=HOME_CB)])
            if data_dir is not None:
                other = "en" if lang == "fa" else "fa"
                rows.append([InlineKeyboardButton(
                    text=("🌐 Platform language: English" if lang == "fa" else "🌐 زبان پلتفرم: فارسی"),
                    callback_data=PlatformLangCB(to=other).pack())])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def show(target: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup | None) -> None:
        if isinstance(target, CallbackQuery):
            message = target.message if isinstance(target.message, Message) else None
            if message is not None:
                try:
                    await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                            disable_web_page_preview=True)
                    return
                except TelegramBadRequest as exc:
                    if "not modified" in str(exc).lower():
                        return
                await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                     disable_web_page_preview=True)
            return
        await target.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)

    async def edit(bot: Bot, sent: Message, text: str, markup: InlineKeyboardMarkup | None) -> None:
        try:
            await bot.edit_message_text(text=text, chat_id=sent.chat.id, message_id=sent.message_id,
                                        parse_mode=ParseMode.HTML, reply_markup=markup,
                                        disable_web_page_preview=True)
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc).lower():
                await bot.send_message(chat_id=sent.chat.id, text=text, parse_mode=ParseMode.HTML,
                                       reply_markup=markup, disable_web_page_preview=True)

    async def ack(callback: CallbackQuery, text: str | None = None, alert: bool = False) -> None:
        try:
            await callback.answer(text, show_alert=alert)
        except TelegramBadRequest:
            pass

    async def my_bots(user_id: int, lang: str = i18n.DEFAULT_LANGUAGE) -> tuple[str, InlineKeyboardMarkup]:
        records = await registry.list_tenants(user_id=user_id)
        if not records:
            return (i18n.t("master.my_bots.empty", lang),
                    InlineKeyboardMarkup(inline_keyboard=[
                        [btn(i18n.t("master.btn_connect", lang), "connect")],
                        [btn(i18n.t("master.btn_menu", lang), "home")]]))
        rows = [[btn(f"{'🚫' if r.locked_by_admin else ('🟢' if r.enabled else '⏸')} @{r.username}",
                    "card", r.bot_id)] for r in records]
        rows.append([btn(i18n.t("master.btn_connect", lang), "connect"), btn(i18n.t("master.btn_menu", lang), "home")])
        return (i18n.t("master.my_bots.title", lang, count=len(records)),
                InlineKeyboardMarkup(inline_keyboard=rows))

    async def bot_card(record: Any, lang: str = i18n.DEFAULT_LANGUAGE) -> tuple[str, InlineKeyboardMarkup]:
        if record.locked_by_admin:
            state = i18n.t("master.state.admin_disabled", lang)
        elif record.enabled:
            state = state_label(manager.runtime_state(record.bot_id), lang)
        else:
            state = i18n.t("master.state.paused", lang)
        lines = [f"🤖 <b>@{html.escape(record.username)}</b>", f"🆔 <b>ID:</b> <code>{record.bot_id}</code>",
                 i18n.t("master.card.status_line", lang, state=state), ""]
        service = controller.current() if controller is not None else None
        if service is None:
            lines.append(i18n.t("master.card.service_off", lang))
            plan_row: list[InlineKeyboardButton] = []
            lang_row: list[InlineKeyboardButton] = []
        else:
            files = service.for_tenant(record.bot_id)
            usage = await files.usage()
            settings = await files.settings()
            banned = await files.count_users(banned=True)
            storage_suffix = (i18n.t("master.card.storage_quota_suffix", lang, quota=settings.quota_mb)
                              if settings.quota_mb else i18n.t("master.card.storage_unlimited_suffix", lang))
            file_service_status = (i18n.t("master.card.on", lang) if settings.enabled
                                   else i18n.t("master.card.off", lang))
            lines += [
                i18n.t("master.card.stats_title", lang),
                i18n.t("master.card.users_line", lang, total=usage["users"], active=usage["users"] - banned),
                i18n.t("master.card.banned_line", lang, count=banned),
                i18n.t("master.card.files_line", lang, count=usage["files"]),
                i18n.t("master.card.downloads_line", lang, count=usage["downloads"]),
                i18n.t("master.card.links_line", lang, count=usage["links"]),
                i18n.t("master.card.storage_line", lang, stored=human_size(usage["stored"])) + storage_suffix,
                i18n.t("master.card.file_service_line", lang, status=file_service_status),
            ]
            plan = await files.current_plan()
            if plan is not None:
                plan_record, plan_expires = plan
                plan_suffix = (i18n.t("master.card.plan_until_suffix", lang, date=plan_expires[:10])
                              if plan_expires else i18n.t("master.card.plan_no_expiry_suffix", lang))
                lines.append(i18n.t("master.card.plan_line", lang, name=html.escape(plan_record.name))
                             + plan_suffix)
                if plan_record.max_file_mb or plan_record.per_user_quota_mb:
                    lines.append(i18n.t("master.card.plan_limits_line", lang,
                                        file_cap=quota_label(plan_record.max_file_mb, lang),
                                        user_cap=quota_label(plan_record.per_user_quota_mb, lang)))
            else:
                lines.append(i18n.t("master.card.plan_none", lang))
            plan_row = [InlineKeyboardButton(text=i18n.t("master.btn_upgrade_plan", lang),
                                             callback_data=PlanCB(action="plans", bot_id=record.bot_id).pack())]
            lines.append(f"🌐 زبان پیام‌های ربات: {'فارسی' if settings.language == 'fa' else 'English'}")
            lang_row = [InlineKeyboardButton(
                text=("🌐 Switch to English" if settings.language == "fa" else "🌐 سوئیچ به فارسی"),
                callback_data=LangCB(bot_id=record.bot_id,
                                     to="en" if settings.language == "fa" else "fa").pack())]
        rows = [
            [InlineKeyboardButton(text=f"↗️ باز کردن @{record.username}", url=f"https://t.me/{record.username}")],
            [btn(i18n.t("master.btn_toggle_stop", lang) if record.enabled
                 else i18n.t("master.btn_toggle_start", lang), "toggle", record.bot_id),
             btn(i18n.t("master.btn_refresh", lang), "card", record.bot_id)] if not (record.locked_by_admin and not record.enabled)
            else [btn(i18n.t("master.btn_refresh", lang), "card", record.bot_id)],
            *([plan_row] if plan_row else []),
            *([lang_row] if lang_row else []),
            [btn(i18n.t("master.btn_delete_bot", lang), "ask_rm", record.bot_id),
             btn(i18n.t("master.btn_back_to_my_bots", lang), "mine")],
        ]
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    async def owned(user_id: int, bot_id: int) -> Any:
        record = await registry.get(bot_id)
        if record is None or record.user_id != user_id:
            return None  # another user's bot behaves exactly like an unknown one
        return record

    def quota_label(mb: int, lang: str = i18n.DEFAULT_LANGUAGE) -> str:
        # lang defaults to fa: plan_menu (below) calls this without a lang argument and stays
        # Persian-only by design (plan/payment screens are out of this i18n effort's scope).
        return i18n.t("master.quota.unlimited", lang) if mb == 0 else f"{mb:,} MB"

    async def plan_menu(service: Any, record: Any) -> tuple[str, InlineKeyboardMarkup]:
        tenant = service.for_tenant(record.bot_id)
        current = await tenant.current_plan()
        lines = [f"💳 <b>پلن ربات @{html.escape(record.username)}</b>", ""]
        if current is not None:
            plan, expires_at = current
            lines += [f"✅ پلن فعال: <b>{html.escape(plan.name)}</b>",
                     f"💾 سهمیه: {quota_label(plan.quota_mb)}",
                     f"⏳ انقضای پلن: {'بدون انقضا' if not expires_at else expires_at[:10]}"]
        else:
            lines.append("شما اکنون پلن پولی فعالی ندارید؛ تنظیمات پیشفرض پلتفرم اعمال میشود.")
        lines.append("")
        if not service.config.manual_payment_configured:
            lines.append("⚠️ مدیر پلتفرم هنوز روش پرداخت کارتبهکارت را تنظیم نکرده است.")
            rows = [[btn("↩️ بازگشت", "card", record.bot_id)]]
            return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)
        plans = await service.store.list_plans(active_only=True)
        if not plans:
            lines.append("در حال حاضر پلنی برای ارتقا تعریف نشده است.")
            rows = [[btn("↩️ بازگشت", "card", record.bot_id)]]
            return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)
        lines.append("برای ارتقا یا تمدید، یکی از پلنهای زیر را انتخاب کنید:")
        rows = [[InlineKeyboardButton(
            text=f"{p.name} — {p.price_toman:,} تومان",
            callback_data=PlanCB(action="pick", bot_id=record.bot_id, plan_id=p.id).pack())] for p in plans]
        rows.append([btn("↩️ بازگشت", "card", record.bot_id)])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    def plan_pay(service: Any, record: Any, plan: Any) -> tuple[str, InlineKeyboardMarkup]:
        lines = [f"💳 <b>ارتقا به «{html.escape(plan.name)}»</b>", "",
                 f"💰 مبلغ: <b>{plan.price_toman:,} تومان</b>", "",
                 f"💳 شماره کارت: <code>{html.escape(service.config.card_number)}</code>"]
        if service.config.card_holder:
            lines.append(f"👤 به نام: {html.escape(service.config.card_holder)}")
        lines += ["", "پس از واریز، <b>عکس رسید</b> را همینجا بفرستید. برای انصراف /cancel."]
        rows = [[btn("↩️ انصراف", "card", record.bot_id)]]
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext) -> None:
        await state.clear()
        user_id = message.from_user.id if message.from_user else 0
        lang = platform_lang()
        await show(message, i18n.t("master.welcome", lang), menu(user_id, lang))

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        user_id = message.from_user.id if message.from_user else 0
        lang = platform_lang()
        await show(message, i18n.t("bot.cancelled", lang), menu(user_id, lang))

    @router.message(Command("connect_bot"))
    async def connect_command(message: Message, state: FSMContext) -> None:
        await state.set_state(Connect.token)
        lang = platform_lang()
        await show(message, i18n.t("master.connect_help", lang), InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=i18n.t("master.btn_botfather", lang), url="https://t.me/BotFather")],
            [btn(i18n.t("master.btn_cancel", lang), "home")]]))

    @router.message(Connect.token, F.text)
    async def receive_token(message: Message, state: FSMContext, bot: Bot) -> None:
        user_id = message.from_user.id if message.from_user else 0
        token = (message.text or "").strip()
        lang = platform_lang()
        try:
            await message.delete()  # the token must not stay in the chat history
            removed = True
        except (TelegramBadRequest, TelegramForbiddenError):
            removed = False
        warn = "" if removed else i18n.t("master.token.delete_warning", lang)
        if token.startswith("/"):
            await state.clear()
            await show(message, i18n.t("bot.cancelled", lang), menu(user_id, lang))
            return
        if not BOT_TOKEN_RE.fullmatch(token):
            await message.answer(i18n.t("master.token.invalid_format", lang) + warn,
                                 parse_mode=ParseMode.HTML)
            return
        if not connect_limiter.allow(user_id):
            await state.clear()
            await message.answer(i18n.t("master.token.rate_limited", lang) + warn)
            return
        checking = await message.answer(i18n.t("master.token.checking", lang))
        result = await probe(token)
        if isinstance(result, str):
            reason = i18n.t(f"master.token.reason_{result}", lang)
            await edit(bot, checking, i18n.t("master.token.probe_failed", lang, reason=reason) + warn, None)
            return
        if not result.is_bot or result.id == master_bot_id:
            await edit(bot, checking, i18n.t("master.token.is_master_bot", lang) + warn, None)
            return
        try:
            record = await registry.add(user_id=user_id, bot_id=result.id, username=result.username,
                                        token=token, unlimited=user_id in admin_ids)
        except BotTaken:
            await edit(bot, checking, i18n.t("master.token.taken", lang) + warn, None)
            return
        except LimitReached:
            await state.clear()
            await edit(bot, checking, i18n.t("master.token.limit_reached", lang) + warn,
                       InlineKeyboardMarkup(inline_keyboard=[[btn(i18n.t("master.btn_mine", lang), "mine")]]))
            return
        await state.clear()
        await manager.restart_tenant(record.bot_id)
        note = ""
        if controller is None or controller.current() is None:
            note = i18n.t("master.token.service_off_note", lang)
        await edit(bot, checking,
                   i18n.t("master.token.connected", lang, username=html.escape(result.username)) + note + warn,
                   InlineKeyboardMarkup(inline_keyboard=[
                       [InlineKeyboardButton(text=i18n.t("master.btn_open_bot", lang, username=result.username),
                                             url=f"https://t.me/{result.username}")],
                       [btn(i18n.t("master.btn_mine", lang), "mine")]]))

    @router.message(Connect.token)
    async def token_not_text(message: Message) -> None:
        await message.answer(i18n.t("master.token.not_text", platform_lang()))

    @router.callback_query(PlanCB.filter())
    async def on_plan(callback: CallbackQuery, callback_data: PlanCB, state: FSMContext) -> None:
        user_id = callback.from_user.id
        record = await owned(user_id, callback_data.bot_id)
        if record is None:
            await ack(callback, "این ربات پیدا نشد.", alert=True)
            return
        service = controller.current() if controller is not None else None
        if service is None:
            await ack(callback, "سرویس فایل روشن نیست.", alert=True)
            return
        if callback_data.action == "plans":
            await ack(callback)
            await show(callback, *(await plan_menu(service, record)))
        elif callback_data.action == "pick":
            plan = await service.store.get_plan(callback_data.plan_id)
            if plan is None or not plan.active:
                await ack(callback, "این پلن دیگر در دسترس نیست.", alert=True)
                await show(callback, *(await plan_menu(service, record)))
                return
            if not service.config.manual_payment_configured:
                await ack(callback, "روش پرداخت هنوز تنظیم نشده است.", alert=True)
                return
            await state.set_state(ReceiptUpload.photo)
            await state.update_data(bot_id=record.bot_id, plan_id=plan.id)
            await ack(callback)
            await show(callback, *plan_pay(service, record, plan))
        else:
            await ack(callback)

    @router.callback_query(LangCB.filter())
    async def on_lang(callback: CallbackQuery, callback_data: LangCB) -> None:
        from zikomedia.i18n import SUPPORTED_LANGUAGES
        user_id = callback.from_user.id
        record = await owned(user_id, callback_data.bot_id)
        if record is None:
            await ack(callback, "این ربات پیدا نشد.", alert=True)
            return
        service = controller.current() if controller is not None else None
        if service is None or callback_data.to not in SUPPORTED_LANGUAGES:
            await ack(callback, "سرویس فایل روشن نیست.", alert=True)
            return
        await service.for_tenant(record.bot_id).update_settings(f"owner:{user_id}", language=callback_data.to)
        await ack(callback, "زبان تغییر کرد" if callback_data.to == "fa" else "Language changed")
        await show(callback, *(await bot_card(record, platform_lang())))

    @router.callback_query(PlatformLangCB.filter())
    async def on_platform_lang(callback: CallbackQuery, callback_data: PlatformLangCB) -> None:
        # Admin-only: this switches the welcome/connect/help screens for EVERY user of the master
        # bot, unlike on_lang above (one tenant's own bot messages).
        user_id = callback.from_user.id
        if user_id not in admin_ids:
            await ack(callback, "این قابلیت فقط برای مدیر پلتفرم است.", alert=True)
            return
        if data_dir is None or callback_data.to not in i18n.SUPPORTED_LANGUAGES:
            await ack(callback, "این قابلیت در دسترس نیست.", alert=True)
            return
        import asyncio
        await asyncio.to_thread(i18n.save_platform_language, data_dir, callback_data.to)
        lang = callback_data.to
        await ack(callback, "زبان تغییر کرد" if lang == "fa" else "Language changed")
        await show(callback, i18n.t("master.welcome", lang), menu(user_id, lang))

    @router.message(ReceiptUpload.photo, F.photo)
    async def receive_receipt(message: Message, state: FSMContext, bot: Bot) -> None:
        data = await state.get_data()
        user_id = message.from_user.id if message.from_user else 0
        record = await owned(user_id, int(data.get("bot_id", 0)))
        service = controller.current() if controller is not None else None
        if record is None or service is None:
            await state.clear()
            await message.answer("❌ این درخواست دیگر معتبر نیست. دوباره از «💳 ارتقا پلن» شروع کنید.")
            return
        plan = await service.store.get_plan(int(data.get("plan_id", 0)))
        if plan is None or not plan.active:
            await state.clear()
            await message.answer("❌ این پلن دیگر در دسترس نیست.")
            return
        photo = message.photo[-1] if message.photo else None
        if photo is None:
            await message.answer("لطفاً عکس رسید را بفرستید یا /cancel.")
            return
        # Finding #6 (1.6.0 review): file_unique_id alone only catches a re-send of the exact
        # same Telegram message/file -- it changes if the same image is re-uploaded fresh or a
        # new screenshot of it is taken. Downloading the actual bytes to hash them (SHA-256,
        # migration 12) catches that case too. Best-effort and never blocks submission: any
        # failure here (download error, outsized photo) just leaves photo_sha256 as None, same
        # as an old receipt that predates this column.
        photo_sha256: str | None = None
        if not photo.file_size or photo.file_size <= 20 * 1024 * 1024:
            try:
                buf = BytesIO()
                info = await bot.get_file(photo.file_id)
                if info.file_path:
                    await bot.download_file(info.file_path, destination=buf)
                    photo_sha256 = hashlib.sha256(buf.getvalue()).hexdigest()
            except Exception:
                logger.info("Receipt photo hash failed; continuing without it", exc_info=True)
        try:
            new_receipt = await service.for_tenant(record.bot_id).submit_receipt(
                requested_by=user_id, plan_id=plan.id, amount_toman=plan.price_toman,
                photo_file_id=photo.file_id, photo_unique_id=photo.file_unique_id,
                photo_sha256=photo_sha256)
        except (NotFound, ValueError) as exc:
            await message.answer(f"❌ ثبت رسید ناموفق بود: {html.escape(str(exc))}")
            return
        await state.clear()
        await message.answer("✅ رسید شما ثبت شد و در انتظار بررسی مدیر است؛ پس از تأیید پلن فعال میشود.")
        # Same photo already used elsewhere (any tenant, any status): flagged to the admin, never
        # blocked here -- a legitimate resubmission (e.g. after an earlier rejection) must still
        # go through normally; only the reviewer gets to decide.
        duplicates = await service.store.find_receipts_by_photo(
            photo.file_unique_id, photo_sha256=photo_sha256, exclude_id=new_receipt.id)
        hook = service.hooks.notify_admins
        if hook is not None:
            try:
                warn = (f" ⚠️ این عکس رسید قبلاً {len(duplicates)} بار دیگر ارسال شده بود؛ قبل از تأیید بررسی شود."
                       if duplicates else "")
                await hook(f"🧾 رسید پرداخت جدید برای بررسی: ربات @{record.username}، پلن «{plan.name}»."
                          f"{warn} از «📁 تنظیمات فایل و لینک → رسیدهای در انتظار» بررسی کنید.")
            except Exception:
                logger.info("Admin receipt notification failed", exc_info=True)

    @router.message(ReceiptUpload.photo)
    async def receipt_not_photo(message: Message) -> None:
        await message.answer("لطفاً فقط عکس رسید واریز را بفرستید یا /cancel.")

    @router.callback_query(MenuCB.filter())
    async def on_menu(callback: CallbackQuery, callback_data: MenuCB, state: FSMContext) -> None:
        user_id = callback.from_user.id
        action = callback_data.action
        if action == "home":
            await state.clear()
            await ack(callback)
            lang = platform_lang()
            await show(callback, i18n.t("master.welcome", lang), menu(user_id, lang))
        elif action == "connect":
            await state.set_state(Connect.token)
            await ack(callback)
            lang = platform_lang()
            await show(callback, i18n.t("master.connect_help", lang), InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=i18n.t("master.btn_botfather", lang), url="https://t.me/BotFather")],
                [btn(i18n.t("master.btn_help", lang), "help"), btn(i18n.t("master.btn_cancel", lang), "home")]]))
        elif action == "mine":
            await state.clear()
            await ack(callback)
            await show(callback, *(await my_bots(user_id, platform_lang())))
        elif action in {"card", "toggle", "ask_rm", "rm"}:
            record = await owned(user_id, callback_data.bot_id)
            if record is None:
                await ack(callback, "این ربات پیدا نشد.", alert=True)
                return
            if action == "card":
                await ack(callback)
                await show(callback, *(await bot_card(record, platform_lang())))
            elif action == "toggle":
                enable = not record.enabled
                lang = platform_lang()
                if enable and record.locked_by_admin:
                    await ack(callback, i18n.t("master.toggle.admin_locked", lang), alert=True)
                    return
                changed = await registry.set_tenant_enabled(record.bot_id, enable)
                if changed:
                    if enable:
                        await manager.restart_tenant(record.bot_id)
                    else:
                        await manager.stop_tenant(record.bot_id)
                await ack(callback, i18n.t("master.toggle.started", lang) if enable
                          else i18n.t("master.toggle.stopped", lang))
                await show(callback, *(await bot_card(await registry.get(record.bot_id), lang)))
            elif action == "ask_rm":
                await ack(callback)
                lang = platform_lang()
                await show(callback, i18n.t("master.rm.confirm", lang, username=html.escape(record.username)),
                           InlineKeyboardMarkup(inline_keyboard=[
                               [btn(i18n.t("master.btn_rm_yes", lang), "rm", record.bot_id),
                                btn(i18n.t("master.btn_rm_cancel", lang), "mine")]]))
            else:
                await manager.stop_tenant(record.bot_id)
                await registry.remove(record.bot_id)
                service = controller.current() if controller is not None else None
                if service is not None:
                    # Removes the files, links, users and settings this bot ever had: if the same
                    # Telegram bot is connected again (by anyone), it starts from a clean slate.
                    await service.purge_tenant(record.bot_id)
                lang = platform_lang()
                await ack(callback, i18n.t("master.rm.done", lang))
                await show(callback, *(await my_bots(user_id, lang)))
        elif action == "help":
            await ack(callback)
            lang = platform_lang()
            await show(callback, i18n.t("master.help", lang), InlineKeyboardMarkup(inline_keyboard=[
                [btn(i18n.t("master.btn_connect", lang), "connect")], [btn(i18n.t("master.btn_menu", lang), "home")]]))
        else:
            await ack(callback)

    @router.message(StateFilter(None), MEDIA)
    async def upload_to_master(message: Message) -> None:
        # Reached only when the files router did not take it (not an admin, or service off).
        user_id = message.from_user.id if message.from_user else 0
        lang = platform_lang()
        if user_id in admin_ids and (controller is None or controller.current() is None):
            await show(message, "⏸ سرویس فایل خاموش است. از «📁 تنظیمات فایل و لینک» روشنش کنید.", menu(user_id, lang))
        else:
            await show(message, "📤 برای گرفتن لینک دانلود، اول ربات فایل خودتان را بسازید.", menu(user_id, lang))

    @router.message(StateFilter(None))
    async def anything_else(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        lang = platform_lang()
        await show(message, i18n.t("master.welcome", lang), menu(user_id, lang))

    return router
