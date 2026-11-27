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

from zikomedia.bot import MEDIA
from zikomedia.registry import BotTaken, LimitReached
from zikomedia.settings import BOT_TOKEN_RE
from zikomedia.setup_panel import HOME_CB

logger = logging.getLogger("zikomedia.master")

WELCOME = (
    "👋 به <b>ZIKO Media</b> خوش آمدید.\n\n"
    "ربات فایل اختصاصی خودتان را بسازید: هر فایلی به آن بفرستید، ذخیره میشود و یک لینک دانلود "
    "امن (با رمز، انقضا و سقف دانلود اختیاری) میگیرید."
)
CONNECT_HELP = (
    "🔑 <b>اتصال ربات — مرحله ۱ از ۲</b>\n\n"
    "۱. در @BotFather دستور /newbot را بفرستید و نام و یوزرنیم ربات را بدهید.\n"
    "۲. توکنی را که BotFather میدهد همینجا بفرستید.\n\n"
    "پیام توکن بلافاصله حذف و توکن رمزنگاریشده ذخیره میشود. انصراف: /cancel"
)
STATE_LABEL = {"running": "🟢 فعال", "starting": "🟡 در حال راهاندازی", "backoff": "🟠 تلاش مجدد",
               "token_revoked": "🔴 توکن باطل", "stopped": "⚪️ متوقف"}


@dataclass(frozen=True, slots=True)
class Identity:
    id: int
    username: str
    is_bot: bool


ProbeResult = Identity | str  # Identity, or "invalid" | "rejected" | "network"


async def probe_token(token: str) -> ProbeResult:
    """Asks Telegram who owns ``token`` (getMe) without keeping the client."""
    from aiogram.utils.token import TokenValidationError
    try:
        bot = Bot(token=token)
    except TokenValidationError:
        return "invalid"
    try:
        me = await bot.get_me()
    except TelegramUnauthorizedError:
        return "rejected"
    except Exception:  # network problems; the token is never logged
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

    def menu(user_id: int) -> InlineKeyboardMarkup:
        rows = [[btn("➕ اتصال ربات جدید", "connect")], [btn("🤖 رباتهای من", "mine")]]
        if user_id in admin_ids:
            rows.append([InlineKeyboardButton(text="📁 تنظیمات فایل و لینک", callback_data=HOME_CB)])
        rows.append([btn("❓ راهنما", "help")])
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
            return ("🤖 هنوز رباتی وصل نکردهاید.",
                    InlineKeyboardMarkup(inline_keyboard=[[btn("➕ اتصال ربات جدید", "connect")],
                                                          [btn("↩️ منو", "home")]]))
        lines = ["🤖 <b>رباتهای شما</b>", ""]
        rows: list[list[InlineKeyboardButton]] = []
        for r in records:
            state = STATE_LABEL.get(manager.runtime_state(r.bot_id), "⚪️") if r.enabled else "⏸ متوقف"
            lines.append(f"• @{html.escape(r.username)} — {state}")
            rows.append([
                InlineKeyboardButton(text=f"↗️ @{r.username}", url=f"https://t.me/{r.username}"),
                btn("⏸ توقف" if r.enabled else "▶️ اجرا", "toggle", r.bot_id),
                btn("🗑 حذف", "ask_rm", r.bot_id),
            ])
        rows.append([btn("↩️ منو", "home")])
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
                   "ربات خودتان را باز کنید، /start بزنید و یک فایل بفرستید تا لینک دانلود بگیرید.\n"
                   "پنل وب: داخل ربات خودتان /panel" + note + warn,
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
                [btn("↩️ انصراف", "home")]]))
        elif action == "mine":
            await state.clear()
            await ack(callback)
            await show(callback, *(await my_bots(user_id)))
        elif action in {"toggle", "ask_rm", "rm"}:
            record = await owned(user_id, callback_data.bot_id)
            if record is None:
                await ack(callback, "این ربات پیدا نشد.", alert=True)
                return
            if action == "toggle":
                enable = not record.enabled
                await registry.set_tenant_enabled(record.bot_id, enable)
                if enable:
                    await manager.restart_tenant(record.bot_id)
                else:
                    await manager.stop_tenant(record.bot_id)
                await ack(callback, "اجرا شد" if enable else "متوقف شد")
                await show(callback, *(await my_bots(user_id)))
            elif action == "ask_rm":
                await ack(callback)
                await show(callback, f"🗑 ربات @{html.escape(record.username)} از ZIKO Media جدا شود؟\n\n"
                                     "فایلها و لینکهای فعلی تا زمان انقضا باقی میمانند.",
                           InlineKeyboardMarkup(inline_keyboard=[
                               [btn("✅ بله، جدا کن", "rm", record.bot_id), btn("✖️ انصراف", "mine")]]))
            else:
                await manager.stop_tenant(record.bot_id)
                await registry.remove(record.bot_id)
                await ack(callback, "ربات جدا شد")
                await show(callback, *(await my_bots(user_id)))
        elif action == "help":
            await ack(callback)
            await show(callback, (
                "❓ <b>راهنما</b>\n\n"
                "۱. «➕ اتصال ربات جدید» و ساخت ربات در @BotFather\n"
                "۲. فرستادن توکن در همین گفتگو\n"
                "۳. فرستادن فایل به ربات خودتان ← لینک دانلود\n\n"
                "در ربات خودتان: /files فایلها، /panel پنل وب."), menu(user_id))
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
