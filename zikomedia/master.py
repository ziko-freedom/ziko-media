"""Master bot: menu, connecting a child bot step by step, managing one's own bots."""
from __future__ import annotations

import html
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from zikomedia.bot import MEDIA, human_size
from zikomedia.ratelimit import SlidingWindow
from zikomedia.registry import BotTaken, LimitReached
from zikomedia.retry import retry_telegram
from zikomedia.settings import BOT_TOKEN_RE
from zikomedia.setup_panel import HOME_CB

logger = logging.getLogger("zikomedia.master")

WELCOME = (
    "به <b>ZIKO Media</b> خوش آمدید 👋\n\n"
    "اینجا میتوانید در چند دقیقه ربات آپلود اختصاصی خودتان را بسازید 👇\n\n"
    "➕ <b>ساخت ربات جدید</b> — ساخت ربات در ۳ قدم\n"
    "🤖 <b>رباتهای من</b> — مدیریت و آمار رباتهای قبلی\n"
    "📖 <b>راهنما</b> — آموزش قدمبهقدم\n\n"
    "⚠️ <b>قبل از ساخت ربات، قوانین را بخوانید:</b>\n"
    "• مسئولیت فایلها و محتوای ربات با خودتان است.\n"
    "• از توکن رباتتان محافظت کنید و آن را به کسی ندهید."
)
CONNECT_HELP = (
    "➕ <b>ساخت ربات جدید — ۳ قدم ساده:</b>\n\n"
    "1️⃣ به <b>@BotFather</b> بروید و با دستور <code>/newbot</code> یک ربات بسازید.\n"
    "2️⃣ توکنی را که BotFather میدهد <b>کپی</b> کنید.\n"
    "3️⃣ توکن را <b>همینجا بفرستید</b> — بررسی و ثبتش میکنم ✅\n\n"
    "💡 اگر ربات قبلی دارید و توکن جدید گرفتهاید، با ارسال توکن جدید همان ربات بهروز میشود.\n"
    "🔒 پیام توکن بلافاصله حذف و توکن رمزنگاریشده ذخیره میشود. انصراف: /cancel"
)
HELP = (
    "📖 <b>راهنما</b>\n\n"
    "<b>ساخت ربات</b>\n"
    "۱. «➕ ساخت ربات جدید» را بزنید.\n"
    "۲. در @BotFather با <code>/newbot</code> ربات بسازید و توکن را کپی کنید.\n"
    "۳. توکن را اینجا بفرستید.\n\n"
    "<b>استفاده</b>\n"
    "ربات خودتان را باز کنید و /start بزنید. با دکمههای پایین صفحه:\n"
    "⬆️ آپلود فایل · 📂 آپلود گروهی · 📊 آمار · 📢 پیام همگانی · ⚙️ تنظیمات · 🚫 خاموش/روشن\n\n"
    "هر فایلی بفرستید، یک لینک دانلود امن میگیرید. رمز، انقضا و سقف دانلود لینکها از پنل وب (/panel) تنظیم میشود."
)
STATE_LABEL = {"running": "🟢 فعال", "starting": "🟡 در حال راهاندازی", "backoff": "🟠 تلاش مجدد",
               "token_revoked": "🔴 توکن باطل", "stopped": "⚪️ متوقف"}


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
    except Exception:  # still failing after retries; the token is never logged
        return "network"
    finally:
        await bot.session.close()
    return Identity(me.id, me.username or "", bool(me.is_bot))


class Connect(StatesGroup):
    token = State()


class MenuCB(CallbackData, prefix="zm"):
    action: str  # home | connect | mine | toggle | ask_rm | rm | help
    bot_id: int = 0


def btn(text: str, action: str, bot_id: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=MenuCB(action=action, bot_id=bot_id).pack())


def create_master_router(
    *, registry: Any, manager: Any, controller: Any, admin_ids: frozenset[int], master_bot_id: int,
    probe: Callable[[str], Awaitable[ProbeResult]] = probe_token,
) -> Router:
    router = Router(name="master")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    # Bounds how fast ANY one user can submit candidate tokens. Without this, someone who has a
    # leaked bot token (or is just guessing at scale) could script many rapid attempts to claim
    # it before its real owner connects it themselves -- BotTaken only protects whoever gets
    # there first, so the submission rate itself needs a limit too.
    connect_limiter = SlidingWindow(5, window=600)

    def menu(user_id: int) -> InlineKeyboardMarkup:
        rows = [[btn("➕ ساخت ربات جدید", "connect")], [btn("🤖 رباتهای من", "mine"), btn("📖 راهنما", "help")]]
        if user_id in admin_ids:
            rows.append([InlineKeyboardButton(text="📁 تنظیمات فایل و لینک (مدیر)", callback_data=HOME_CB)])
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

    async def my_bots(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
        records = await registry.list_tenants(user_id=user_id)
        if not records:
            return ("🤖 هنوز رباتی نساختهاید.",
                    InlineKeyboardMarkup(inline_keyboard=[[btn("➕ ساخت ربات جدید", "connect")],
                                                          [btn("↩️ منو", "home")]]))
        rows = [[btn(f"{'🚫' if r.locked_by_admin else ('🟢' if r.enabled else '⏸')} @{r.username}",
                    "card", r.bot_id)] for r in records]
        rows.append([btn("➕ ساخت ربات جدید", "connect"), btn("↩️ منو", "home")])
        return (f"🤖 <b>رباتهای من</b> ({len(records)})\n\nرباتی را برای دیدن آمار و مدیریت انتخاب کنید.",
                InlineKeyboardMarkup(inline_keyboard=rows))

    async def bot_card(record: Any) -> tuple[str, InlineKeyboardMarkup]:
        if record.locked_by_admin:
            state = "🚫 غیرفعال شده توسط مدیر"
        elif record.enabled:
            state = STATE_LABEL.get(manager.runtime_state(record.bot_id), "⚪️")
        else:
            state = "⏸ متوقف"
        lines = [f"🤖 <b>@{html.escape(record.username)}</b>", f"🆔 <b>ID:</b> <code>{record.bot_id}</code>",
                 f"⚡️ وضعیت: {state}", ""]
        service = controller.current() if controller is not None else None
        if service is None:
            lines.append("⏸ سرویس فایل هنوز روشن نشده است.")
        else:
            files = service.for_tenant(record.bot_id)
            usage = await files.usage()
            settings = await files.settings()
            banned = await files.count_users(banned=True)
            lines += [
                "📊 <b>آمار کامل ربات</b>",
                f"👥 کاربران: {usage['users']:,} (فعال: {usage['users'] - banned:,})",
                f"🚫 مسدود: {banned:,}",
                f"📁 فایلها: {usage['files']:,}",
                f"⬇️ دانلودها: {usage['downloads']:,}",
                f"🔗 لینکهای فعال: {usage['links']:,}",
                f"💾 فضای سرور: {human_size(usage['stored'])}"
                + (f" از {settings.quota_mb:,} MB" if settings.quota_mb else " (نامحدود)"),
                f"🔌 سرویس فایل ربات: {'🟢 روشن' if settings.enabled else '🔴 خاموش'}",
            ]
        rows = [
            [InlineKeyboardButton(text=f"↗️ باز کردن @{record.username}", url=f"https://t.me/{record.username}")],
            [btn("⏸ توقف ربات" if record.enabled else "▶️ اجرای ربات", "toggle", record.bot_id),
             btn("🔄 بروزرسانی", "card", record.bot_id)] if not (record.locked_by_admin and not record.enabled)
            else [btn("🔄 بروزرسانی", "card", record.bot_id)],
            [btn("🗑 حذف ربات", "ask_rm", record.bot_id), btn("↩️ رباتهای من", "mine")],
        ]
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    async def owned(user_id: int, bot_id: int) -> Any:
        record = await registry.get(bot_id)
        if record is None or record.user_id != user_id:
            return None  # another user's bot behaves exactly like an unknown one
        return record

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext) -> None:
        await state.clear()
        user_id = message.from_user.id if message.from_user else 0
        await show(message, WELCOME, menu(user_id))

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        user_id = message.from_user.id if message.from_user else 0
        await show(message, "✖️ لغو شد.", menu(user_id))

    @router.message(Command("connect_bot"))
    async def connect_command(message: Message, state: FSMContext) -> None:
        await state.set_state(Connect.token)
        await show(message, CONNECT_HELP, InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⚙️ باز کردن @BotFather", url="https://t.me/BotFather")],
            [btn("↩️ انصراف", "home")]]))

    @router.message(Connect.token, F.text)
    async def receive_token(message: Message, state: FSMContext, bot: Bot) -> None:
        user_id = message.from_user.id if message.from_user else 0
        token = (message.text or "").strip()
        try:
            await message.delete()  # the token must not stay in the chat history
            removed = True
        except (TelegramBadRequest, TelegramForbiddenError):
            removed = False
        warn = "" if removed else "\n\n⚠️ پیام توکن حذف نشد؛ لطفاً آن را دستی پاک کنید."
        if token.startswith("/"):
            await state.clear()
            await show(message, "✖️ لغو شد.", menu(user_id))
            return
        if not BOT_TOKEN_RE.fullmatch(token):
            await message.answer("❌ این شبیه توکن BotFather نیست (مثل <code>123456:ABC…</code>). "
                                 "دوباره بفرستید یا /cancel." + warn, parse_mode=ParseMode.HTML)
            return
        if not connect_limiter.allow(user_id):
            await state.clear()
            await message.answer("⏳ تعداد تلاش برای اتصال ربات زیاد بود. ۱۰ دقیقه بعد دوباره امتحان کنید." + warn)
            return
        checking = await message.answer("⏳ در حال بررسی توکن با تلگرام…")
        result = await probe(token)
        if isinstance(result, str):
            reason = {"invalid": "قالب توکن نامعتبر است.",
                      "rejected": "تلگرام این توکن را قبول نکرد (اشتباه یا باطل شده).",
                      "network": "ارتباط با تلگرام برقرار نشد؛ چند لحظه بعد دوباره بفرستید."}[result]
            await edit(bot, checking, f"❌ {reason}\nدوباره بفرستید یا /cancel.{warn}", None)
            return
        if not result.is_bot or result.id == master_bot_id:
            await edit(bot, checking, "❌ این توکن را نمیشود استفاده کرد (ربات اصلی ZIKO Media است)." + warn, None)
            return
        try:
            record = await registry.add(user_id=user_id, bot_id=result.id, username=result.username,
                                        token=token, unlimited=user_id in admin_ids)
        except BotTaken:
            await edit(bot, checking, "❌ این ربات قبلاً توسط کاربر دیگری وصل شده است." + warn, None)
            return
        except LimitReached:
            await state.clear()
            await edit(bot, checking, "❌ به سقف تعداد ربات رسیدهاید. اول یکی از رباتهایتان را حذف کنید." + warn,
                       InlineKeyboardMarkup(inline_keyboard=[[btn("🤖 رباتهای من", "mine")]]))
            return
        await state.clear()
        await manager.restart_tenant(record.bot_id)
        note = ""
        if controller is None or controller.current() is None:
            note = "\n\n⏸ سرویس فایل هنوز توسط مدیر پلتفرم روشن نشده؛ بعد از روشن شدن خودکار کار میکند."
        await edit(bot, checking,
                   f"✅ <b>مرحله ۲ از ۲ — ربات @{html.escape(result.username)} وصل شد.</b>\n\n"
                   "ربات خودتان را باز کنید و /start بزنید؛ دکمههای مدیریت پایین صفحه ظاهر میشوند.\n"
                   "هر فایلی بفرستید، لینک دانلود میگیرید." + note + warn,
                   InlineKeyboardMarkup(inline_keyboard=[
                       [InlineKeyboardButton(text=f"↗️ باز کردن @{result.username}",
                                             url=f"https://t.me/{result.username}")],
                       [btn("🤖 رباتهای من", "mine")]]))

    @router.message(Connect.token)
    async def token_not_text(message: Message) -> None:
        await message.answer("لطفاً توکن را بهصورت متن بفرستید یا /cancel.")

    @router.callback_query(MenuCB.filter())
    async def on_menu(callback: CallbackQuery, callback_data: MenuCB, state: FSMContext) -> None:
        user_id = callback.from_user.id
        action = callback_data.action
        if action == "home":
            await state.clear()
            await ack(callback)
            await show(callback, WELCOME, menu(user_id))
        elif action == "connect":
            await state.set_state(Connect.token)
            await ack(callback)
            await show(callback, CONNECT_HELP, InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⚙️ باز کردن @BotFather", url="https://t.me/BotFather")],
                [btn("📖 آموزش ساخت ربات", "help"), btn("↩️ انصراف", "home")]]))
        elif action == "mine":
            await state.clear()
            await ack(callback)
            await show(callback, *(await my_bots(user_id)))
        elif action in {"card", "toggle", "ask_rm", "rm"}:
            record = await owned(user_id, callback_data.bot_id)
            if record is None:
                await ack(callback, "این ربات پیدا نشد.", alert=True)
                return
            if action == "card":
                await ack(callback)
                await show(callback, *(await bot_card(record)))
            elif action == "toggle":
                enable = not record.enabled
                if enable and record.locked_by_admin:
                    await ack(callback, "این ربات توسط مدیر غیرفعال شده است", alert=True)
                    return
                changed = await registry.set_tenant_enabled(record.bot_id, enable)
                if changed:
                    if enable:
                        await manager.restart_tenant(record.bot_id)
                    else:
                        await manager.stop_tenant(record.bot_id)
                await ack(callback, "اجرا شد" if enable else "متوقف شد")
                await show(callback, *(await bot_card(await registry.get(record.bot_id))))
            elif action == "ask_rm":
                await ack(callback)
                await show(callback, f"🗑 ربات @{html.escape(record.username)} از ZIKO Media جدا شود؟\n\n"
                                     "فایلها و لینکهای فعلی تا زمان انقضا باقی میمانند.",
                           InlineKeyboardMarkup(inline_keyboard=[
                               [btn("✅ بله، جدا کن", "rm", record.bot_id), btn("✖️ انصراف", "mine")]]))
            else:
                await manager.stop_tenant(record.bot_id)
                await registry.remove(record.bot_id)
                service = controller.current() if controller is not None else None
                if service is not None:
                    # Removes the files, links, users and settings this bot ever had: if the same
                    # Telegram bot is connected again (by anyone), it starts from a clean slate.
                    await service.purge_tenant(record.bot_id)
                await ack(callback, "ربات جدا شد")
                await show(callback, *(await my_bots(user_id)))
        elif action == "help":
            await ack(callback)
            await show(callback, HELP, InlineKeyboardMarkup(inline_keyboard=[
                [btn("➕ ساخت ربات جدید", "connect")], [btn("↩️ منو", "home")]]))
        else:
            await ack(callback)

    @router.message(StateFilter(None), MEDIA)
    async def upload_to_master(message: Message) -> None:
        # Reached only when the files router did not take it (not an admin, or service off).
        user_id = message.from_user.id if message.from_user else 0
        if user_id in admin_ids and (controller is None or controller.current() is None):
            await show(message, "⏸ سرویس فایل خاموش است. از «📁 تنظیمات فایل و لینک» روشنش کنید.", menu(user_id))
        else:
            await show(message, "📤 برای گرفتن لینک دانلود، اول ربات فایل خودتان را بسازید.", menu(user_id))

    @router.message(StateFilter(None))
    async def anything_else(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        await show(message, WELCOME, menu(user_id))

    return router
