"""Telegram side of ZIKO Media: upload -> link, /files, /panel.

Placement: this router is included BEFORE the existing admin router of a bot. Every handler is
guarded by filters, so a message it does not serve (text, stickers, users without upload rights,
anything sent while an FSM flow is active) falls through to the existing routers unchanged.
Business messages are separate update types and never reach this router: auto-reply is unaffected.
"""
from __future__ import annotations

import asyncio
import html
import logging
from typing import Any

from aiogram import F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import BaseFilter, Command, CommandObject, CommandStart, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

from zikomedia.delivery import (
    CommentCB, JoinCB, ReactCB, ViewDeleteCB, deliver, links_text, telegram_link, view_panel_keyboard,
    view_panel_text,
)
from zikomedia.i18n import t
from zikomedia.ingest import IngestError, extract
from zikomedia.ratelimit import SlidingWindow
from zikomedia.store import FileRecord, verify_password

TOKEN_PATTERN = r"^[A-Za-z0-9_-]{20,64}$"


class Delivery(StatesGroup):
    password = State()
    comment = State()

logger = logging.getLogger("zikomedia.bot")

MEDIA = F.document | F.video | F.audio | F.voice | F.animation | F.video_note | F.photo | F.sticker

# Error code -> i18n key (zikomedia/i18n.py); the {limit_mb}/{quota_mb} placeholders are filled by
# ``t()`` from ``exc.info``, same as the dict of raw templates this replaces.
ERROR_KEYS = {
    "too_large": "error.too_large",
    "quota": "error.quota",
    "suspended": "error.suspended",
    "telegram": "error.telegram",
    "storage": "error.storage",
    "empty": "error.empty",
    "unsupported": "error.unsupported",
    "banned": "error.banned",
    "rate": "error.rate",
}


class FilesCB(CallbackData, prefix="zf"):
    action: str  # new | ask | del | keep
    file_id: int = 0


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


class _Allowed(BaseFilter):
    """Upload rights in this bot. Not allowed (or feature off) -> the update continues to the next router."""

    def __init__(self, provider: Any, tenant_id: int, owner_ids: frozenset[int], *, owners_only: bool) -> None:
        self.provider = provider
        self.tenant_id = tenant_id
        self.owner_ids = owner_ids
        self.owners_only = owners_only

    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user = event.from_user
        service = self.provider()
        if service is None or user is None or user.is_bot:
            return False
        settings = await service.for_tenant(self.tenant_id).settings()
        if not settings.enabled:
            return False
        if user.id in self.owner_ids:
            return True
        return not self.owners_only and settings.upload_policy == "everyone"


async def link_urls(service: Any, bot: Any, tenant_id: int, file: FileRecord, token: str) -> tuple[str, str | None]:
    """(Telegram delivery link, web link or None). The web link exists only when the admin's
    current policy still allows it (web_limit_mb > 0 -- 0 means Telegram-only for everyone,
    even for a file that was stored locally back when a higher limit was in effect), for files
    stored on this server, when the bot has no forced-join channels (checkable only in Telegram)."""
    me = await bot.me()
    web = None
    tenant = service.for_tenant(tenant_id)
    settings = await tenant.settings()
    if settings.web_limit_mb > 0 and file.web_downloadable and not await tenant.required_channels():
        web = service.link_url(token)
    return telegram_link(me.username or "", token), web


def result_text(service: Any, file: FileRecord, token: str, *, deleted_original: bool, brand: str,
                tg_url: str = "", web_url: str | None = None) -> str:
    expiry = file.expires_at.replace("T", " ").removesuffix("Z") + " UTC" if file.expires_at else "بدون انقضا"
    lines = [
        f"✅ فایل ذخیره شد{(' — ' + html.escape(brand)) if brand else ''}",
        "",
        f"📄 <b>{html.escape(file.name)}</b>",
        f"📦 حجم: {human_size(file.size)}",
        f"🗂 نوع: <code>{html.escape(file.mime)}</code>",
        f"⏳ انقضا: {expiry}",
        "",
        links_text(tg_url=tg_url or service.link_url(token), web_url=web_url),
    ]
    if file.storage == "telegram":
        lines += ["", "📦 این فایل بزرگ است و فقط داخل تلگرام تحویل داده می‌شود (بدون محدودیت حجم)."]
    if deleted_original:
        lines += ["", "🧹 پیام اصلی از گفتگو حذف شد؛ فایل همچنان در دسترس است."]
    return "\n".join(lines)


def result_keyboard(service: Any, file_id: int, token: str, *, tg_url: str = "",
                    web_url: str | None = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    buttons = []
    if tg_url:
        buttons.append(InlineKeyboardButton(text="📥 دریافت در تلگرام", url=tg_url))
    if web_url and service.config.telegram_url_buttons:
        buttons.append(InlineKeyboardButton(text="🌐 دانلود مستقیم", url=web_url))
    if buttons:
        rows.append(buttons)
    rows.append([
        InlineKeyboardButton(text="🔁 لینک جدید", callback_data=FilesCB(action="new", file_id=file_id).pack()),
        InlineKeyboardButton(text="🗑 حذف فایل", callback_data=FilesCB(action="ask", file_id=file_id).pack()),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def create_files_router(provider: Any, *, tenant_id: int, owner_ids: frozenset[int]) -> Router:
    """``provider()`` returns the running FilesService, or None while the feature is off."""
    router = Router(name=f"files-{tenant_id}")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    uploader = _Allowed(provider, tenant_id, owner_ids, owners_only=False)
    owner = _Allowed(provider, tenant_id, owner_ids, owners_only=True)
    limiter = SlidingWindow(20)

    # ------------------------------------------------------------ legal commands (any user,
    # regardless of file-service state -- Telegram's Bot Developer Terms of Service require
    # these to be reachable at all times, not conditioned on a product feature being on).
    @router.message(Command("privacy"))
    async def privacy(message: Message) -> None:
        await message.answer(
            "\U0001f512 <b>\u062d\u0631\u06cc\u0645 \u062e\u0635\u0648\u0635\u06cc</b>\n\n"
            "\u0641\u0627\u06cc\u0644\u06cc \u06a9\u0647 \u0628\u0631\u0627\u06cc \u0627\u06cc\u0646 \u0631\u0628\u0627\u062a \u0645\u06cc\u200c\u0641\u0631\u0633\u062a\u06cc\u062f \u0631\u0648\u06cc \u0633\u0631\u0648\u0631 \u0645\u062f\u06cc\u0631 \u0627\u06cc\u0646 \u0631\u0628\u0627\u062a \u0630\u062e\u06cc\u0631\u0647 \u0645\u06cc\u200c\u0634\u0648\u062f \u062a\u0627 \u0644\u06cc\u0646\u06a9 \u062f\u0627\u0646\u0644\u0648\u062f \u0628\u0633\u0627\u0632\u062f. \u0634\u0646\u0627\u0633\u0647\u200c\u06cc "
            "\u06a9\u0627\u0631\u0628\u0631\u06cc\u200c\u062a\u0644\u06af\u0631\u0627\u0645\u06cc \u0634\u0645\u0627 \u0628\u0631\u0627\u06cc \u0634\u0646\u0627\u0633\u0627\u06cc\u06cc \u0641\u0627\u06cc\u0644 \u0628\u0627 \u0634\u0645\u0627 \u0646\u06af\u0647 \u062f\u0627\u0631\u06cc \u0645\u06cc\u200c\u0634\u0648\u062f. \u0645\u062a\u0646 \u062f\u0627\u0646\u0644\u0648\u062f/\u0631\u0645\u0632 \u0641\u0627\u06cc\u0644\u200c\u0647\u0627 "
            "\u0631\u0645\u0632\u0646\u06af\u0627\u0631\u06cc \u0645\u06cc\u200c\u0634\u0648\u062f.\n\n"
            "\u0628\u0631\u0627\u06cc \u062d\u0630\u0641 \u062f\u0627\u062f\u0647\u200c\u0647\u0627\u06cc \u062e\u0648\u062f: /delete_my_data\n"
            "\u0645\u0633\u0626\u0648\u0644 \u067e\u0631\u062f\u0627\u0632\u0634 \u0627\u06cc\u0646 \u0631\u0628\u0627\u062a: \u0635\u0627\u062d\u0628 \u0631\u0628\u0627\u062a (\u0646\u0647 ZIKO Media \u0628\u0647\u200c\u0639\u0646\u0648\u0627\u0646 \u067e\u0644\u0627\u062a\u0641\u0631\u0645).",
            parse_mode=ParseMode.HTML)

    @router.message(Command("terms"))
    async def terms(message: Message) -> None:
        await message.answer(
            "\U0001f4dc <b>\u0634\u0631\u0627\u06cc\u0637 \u0627\u0633\u062a\u0641\u0627\u062f\u0647</b>\n\n"
            "\u0627\u06cc\u0646 \u0631\u0628\u0627\u062a \u0628\u0631\u0627\u06cc \u0630\u062e\u06cc\u0631\u0647\u200c\u0633\u0627\u0632\u06cc \u0648 \u0627\u0634\u062a\u0631\u0627\u06a9\u200c\u06af\u0630\u0627\u0631\u06cc \u0641\u0627\u06cc\u0644 \u0627\u0633\u062a. \u0645\u0633\u0626\u0648\u0644\u06cc\u062a \u0645\u062d\u062a\u0648\u0627\u06cc "
            "\u0628\u0627\u0631\u06af\u0630\u0627\u0631\u06cc\u200c\u0634\u062f\u0647 \u0628\u0627 \u062e\u0648\u062f \u0634\u0645\u0627\u0633\u062a\u061b \u0627\u0631\u0633\u0627\u0644 \u0645\u062d\u062a\u0648\u0627\u06cc \u063a\u06cc\u0631\u0642\u0627\u0646\u0648\u0646\u06cc \u06cc\u0627 \u0646\u0627\u0642\u0636 \u062d\u0642 \u0646\u0634\u0631 \u0645\u062c\u0627\u0632 \u0646\u06cc\u0633\u062a. "
            "\u0627\u06af\u0631 \u0641\u0627\u06cc\u0644\u06cc \u0631\u0627 \u0646\u0627\u0645\u0646\u0627\u0633\u0628 \u0645\u06cc\u200c\u0628\u06cc\u0646\u06cc\u062f\u060c \u0627\u0632 \u0644\u06cc\u0646\u06a9 \u062f\u0627\u0646\u0644\u0648\u062f \u0647\u0645\u0627\u0646 \u0641\u0627\u06cc\u0644 \u06af\u0632\u06cc\u0646\u0647\u200c\u06cc \u00ab\U0001f6a9 \u06af\u0632\u0627\u0631\u0634 \u0627\u06cc\u0646 \u0641\u0627\u06cc\u0644\u00bb \u0631\u0627 \u0628\u0632\u0646\u06cc\u062f.\n\n"
            "\u062e\u062f\u0645\u0627\u062a \u062a\u0644\u06af\u0631\u0627\u0645 \u062a\u0648\u0633\u0637 \u0627\u06cc\u0646 \u0631\u0628\u0627\u062a \u0627\u0631\u0627\u0626\u0647 \u0646\u0645\u06cc\u200c\u0634\u0648\u062f\u061b \u0627\u06cc\u0646 \u06cc\u06a9 \u0627\u0628\u0632\u0627\u0631 \u0645\u0633\u062a\u0642\u0644 \u0633\u0627\u062e\u062a\u0647\u200c\u0634\u062f\u0647 \u0628\u0627 \u0627\u0633\u062a\u0641\u0627\u062f\u0647 \u0627\u0632 Bot API \u062a\u0644\u06af\u0631\u0627\u0645 \u0627\u0633\u062a.",
            parse_mode=ParseMode.HTML)

    @router.message(Command("paysupport"))
    async def paysupport(message: Message) -> None:
        await message.answer(
            "\U0001f4b3 <b>\u067e\u0634\u062a\u06cc\u0628\u0627\u0646\u06cc \u067e\u0631\u062f\u0627\u062e\u062a</b>\n\n"
            "\u067e\u0631\u062f\u0627\u062e\u062a \u0627\u0631\u062a\u0642\u0627\u06cc \u067e\u0644\u0646 \u062f\u0631 \u0627\u06cc\u0646 \u0631\u0628\u0627\u062a \u0628\u0647\u200c\u0635\u0648\u0631\u062a \u062f\u0633\u062a\u06cc (\u06a9\u0627\u0631\u062a\u200c\u0628\u0647\u200c\u06a9\u0627\u0631\u062a) \u0627\u0646\u062c\u0627\u0645 \u0645\u06cc\u200c\u0634\u0648\u062f \u0648 \u062a\u0648\u0633\u0637 \u0633\u06cc\u0633\u062a\u0645 "
            "\u067e\u0631\u062f\u0627\u062e\u062a \u062f\u0627\u062e\u0644\u06cc \u062a\u0644\u06af\u0631\u0627\u0645 \u0645\u0628\u0627\u062f\u0644\u0647 \u0646\u0645\u06cc\u200c\u0634\u0648\u062f.\n\n"
            "\u0628\u0631\u0627\u06cc \u067e\u06cc\u06af\u06cc\u0631\u06cc \u062f\u0631\u0628\u0627\u0631\u0647\u200c\u06cc \u0631\u0633\u06cc\u062f\u06cc \u06a9\u0647 \u0641\u0631\u0633\u062a\u0627\u062f\u0647\u200c\u0627\u06cc\u062f\u060c \u0645\u0633\u062a\u0642\u06cc\u0645 \u0628\u0627 \u0635\u0627\u062d\u0628 \u0631\u0628\u0627\u062a \u062f\u0631 \u0627\u0631\u062a\u0628\u0627\u0637 \u0628\u0627\u0634\u06cc\u062f.",
            parse_mode=ParseMode.HTML)

    @router.message(Command("delete_my_data"))
    async def delete_my_data(message: Message) -> None:
        await message.answer(
            "\U0001f5d1 <b>\u062f\u0631\u062e\u0648\u0627\u0633\u062a \u062d\u0630\u0641 \u062f\u0627\u062f\u0647</b>\n\n"
            "\u0628\u0631\u0627\u06cc \u062f\u06cc\u062f\u0646 \u0648 \u062d\u0630\u0641 \u062a\u06a9\u200c\u062a\u06a9 \u0641\u0627\u06cc\u0644\u200c\u0647\u0627\u06cc \u062e\u0648\u062f\u060c \u0627\u0632 <code>/files</code> \u0627\u0633\u062a\u0641\u0627\u062f\u0647 \u06a9\u0646\u06cc\u062f \u2014 \u062d\u0630\u0641 \u0647\u0645\u0627\u0646\u200c\u062c\u0627 \u0641\u0648\u0631\u06cc "
            "\u0627\u0633\u062a \u0648 \u0646\u06cc\u0627\u0632 \u0628\u0647 \u062a\u0623\u06cc\u06cc\u062f \u062a\u0644\u06af\u0631\u0627\u0645\u06cc \u0646\u062f\u0627\u0631\u062f.\n\n"
            "\u0628\u0631\u0627\u06cc \u062d\u0630\u0641 \u06a9\u0627\u0645\u0644 \u062d\u0633\u0627\u0628 \u062f\u0631 \u0627\u06cc\u0646 \u0631\u0628\u0627\u062a (\u062a\u0645\u0627\u0645 \u0641\u0627\u06cc\u0644\u200c\u0647\u0627\u060c \u0644\u06cc\u0646\u06a9\u200c\u0647\u0627 \u0648 \u0633\u0627\u0628\u0642\u0647\u200c\u06cc \u0627\u0631\u0633\u0627\u0644)\u060c "
            "\u0628\u0627 \u0635\u0627\u062d\u0628 \u0631\u0628\u0627\u062a \u062f\u0631 \u0627\u0631\u062a\u0628\u0627\u0637 \u0628\u0627\u0634\u06cc\u062f.",
            parse_mode=ParseMode.HTML)

    class _Live:
        """Attribute access to the service that is running right now."""

        def __getattr__(self, name: str) -> Any:
            current = provider()
            if current is None:
                raise IngestError("suspended")
            return getattr(current, name)

    service = _Live()

    def files() -> Any:
        return service.for_tenant(tenant_id)

    async def may_manage(user_id: int, file_id: int) -> FileRecord | None:
        record = await files().get_file(file_id)
        if record is None:
            return None
        if user_id in owner_ids or record.uploader_id == user_id:
            return record
        return None

    # ------------------------------------------------------------ delivery (any user)
    password_tries = SlidingWindow(5, window=600)

    @router.message(CommandStart(deep_link=True, magic=F.args.regexp(TOKEN_PATTERN)))
    async def on_link(message: Message, command: CommandObject, state: FSMContext, bot: Any) -> None:
        await state.clear()
        current = provider()
        if current is None:
            await message.answer("⏸ سرویس فایل موقتاً خاموش است. کمی بعد دوباره امتحان کنید.")
            return
        user_id = message.from_user.id if message.from_user else 0
        token = command.args or ""
        outcome = await deliver(bot, current, tenant_id=tenant_id, chat_id=message.chat.id, user_id=user_id,
                                token=token)
        if outcome == "password":
            await state.set_state(Delivery.password)
            await state.update_data(token=token)

    @router.message(Delivery.password, Command("cancel"))
    async def cancel_password(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("✖️ لغو شد.")

    @router.message(Delivery.password, F.text)
    async def on_password(message: Message, state: FSMContext, bot: Any) -> None:
        current = provider()
        token = str((await state.get_data()).get("token", ""))
        user_id = message.from_user.id if message.from_user else 0
        try:
            await message.delete()  # do not leave the password in the chat
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        if current is None:
            await state.clear()
            await message.answer("⏸ سرویس فایل موقتاً خاموش است.")
            return
        view = await current.store.resolve_link(token)
        if view.link is None or not view.password_hash:
            await state.clear()
            await deliver(bot, current, tenant_id=tenant_id, chat_id=message.chat.id, user_id=user_id, token=token)
            return
        if not password_tries.allow((view.link.id, user_id)):
            await state.clear()
            await message.answer("⏳ تلاش‌ها زیاد بود. ۱۰ دقیقه بعد دوباره امتحان کنید.")
            return
        if not await asyncio.to_thread(verify_password, (message.text or "")[:128], view.password_hash):
            await message.answer("❌ رمز نادرست است. دوباره بفرستید یا /cancel.")
            return
        await state.clear()
        await deliver(bot, current, tenant_id=tenant_id, chat_id=message.chat.id, user_id=user_id, token=token,
                      password_ok=True)

    @router.callback_query(JoinCB.filter())
    async def on_joined(callback: CallbackQuery, callback_data: JoinCB, state: FSMContext, bot: Any) -> None:
        current = provider()
        await _answer(callback)
        if current is None or not isinstance(callback.message, Message):
            return
        try:
            await callback.message.delete()
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        outcome = await deliver(bot, current, tenant_id=tenant_id, chat_id=callback.message.chat.id,
                                user_id=callback.from_user.id, token=callback_data.token)
        if outcome == "password":
            await state.set_state(Delivery.password)
            await state.update_data(token=callback_data.token)

    # ------------------------------------------------------------ view panel (any user)
    comment_tries = SlidingWindow(5, window=600)

    @router.callback_query(ReactCB.filter())
    async def on_react(callback: CallbackQuery, callback_data: ReactCB, bot: Any) -> None:
        if provider() is None or not isinstance(callback.message, Message):
            await _answer(callback)
            return
        record = await files().get_file(callback_data.file_id)
        if record is None:
            await _answer(callback, "این فایل پیدا نشد.", alert=True)
            return
        likes, dislikes = await files().set_reaction(record.id, callback.from_user.id, callback_data.kind)
        await _answer(callback, "ثبت شد.")
        await _edit(bot, callback.message, view_panel_text(record.downloads),
                   view_panel_keyboard(record.id, likes=likes, dislikes=dislikes))

    @router.callback_query(ViewDeleteCB.filter())
    async def on_view_delete(callback: CallbackQuery, callback_data: ViewDeleteCB, bot: Any) -> None:
        message = callback.message if isinstance(callback.message, Message) else None
        if callback_data.action == "ask":
            record = await may_manage(callback.from_user.id, callback_data.file_id)
            if record is None:
                await _answer(callback, "این فایل وجود ندارد یا حذف شده است.", alert=True)
                return
            await _answer(callback)
            if message is not None:
                await message.answer(
                    f"🗑 فایل <b>{html.escape(record.name)}</b> و همه‌ی لینک‌هایش حذف شود؟",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(
                            text="✅ بله، حذف کن",
                            callback_data=ViewDeleteCB(file_id=callback_data.file_id, action="yes").pack()),
                        InlineKeyboardButton(
                            text="✖️ انصراف",
                            callback_data=ViewDeleteCB(file_id=callback_data.file_id, action="no").pack()),
                    ]]))
        elif callback_data.action == "yes":
            record = await may_manage(callback.from_user.id, callback_data.file_id)
            if record is None:
                await _answer(callback, "این فایل وجود ندارد یا حذف شده است.", alert=True)
                return
            await service.delete_files(files(), [record.id], actor=f"user:{callback.from_user.id}")
            await _answer(callback, "فایل حذف شد.")
            if message is not None:
                await _edit(bot, message, f"🗑 فایل #{record.id} حذف شد و لینک‌هایش دیگر کار نمی‌کنند.")
        else:
            await _answer(callback, "لغو شد.")
            if message is not None:
                await _edit(bot, message, "✖️ حذف لغو شد.")

    @router.callback_query(CommentCB.filter())
    async def on_comment_ask(callback: CallbackQuery, callback_data: CommentCB, state: FSMContext) -> None:
        if provider() is None:
            await _answer(callback, "⏸ سرویس فایل موقتاً خاموش است.", alert=True)
            return
        record = await files().get_file(callback_data.file_id)
        if record is None:
            await _answer(callback, "این فایل پیدا نشد.", alert=True)
            return
        await _answer(callback)
        await state.set_state(Delivery.comment)
        await state.update_data(file_id=record.id)
        if isinstance(callback.message, Message):
            await callback.message.reply(
                "✍️ نظرت رو بنویس تا برای ادمین‌ها ارسال بشه؛ برای لغو ارسال: /cancel",
                reply_markup=ForceReply(selective=True, input_field_placeholder="نظر شما..."))

    @router.message(Delivery.comment, Command("cancel"))
    async def cancel_comment(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("✖️ لغو شد.")

    @router.message(Delivery.comment, F.text)
    async def on_comment(message: Message, state: FSMContext, bot: Any) -> None:
        user_id = message.from_user.id if message.from_user else 0
        data = await state.get_data()
        await state.clear()
        if provider() is None:
            await message.answer("⏸ سرویس فایل موقتاً خاموش است.")
            return
        record = await files().get_file(int(data.get("file_id", 0)))
        if record is None:
            await message.answer("این فایل دیگر در دسترس نیست.")
            return
        if not comment_tries.allow(user_id):
            await message.answer("⏳ تعداد نظرها زیاد بود. کمی بعد دوباره امتحان کنید.")
            return
        text = (message.text or "").strip()[:2000]
        if not text:
            await message.answer("نظر خالی بود؛ ارسال نشد.")
            return
        sender = message.from_user
        who = f"@{sender.username}" if sender and sender.username else f"آیدی {user_id}"
        note = (f"💬 <b>نظر جدید</b> درباره‌ی <b>{html.escape(record.name)}</b> (#{record.id})\n"
               f"از {html.escape(who)}:\n\n{html.escape(text)}")
        # Recorded BEFORE trying delivery: if no admin is reachable right now (none has started
        # this bot's chat yet, or all have blocked it), the comment's own text must still be
        # readable later -- it must never exist only inside a Telegram message nobody got.
        await files().audit(f"user:{user_id}", "comment", str(record.id), text)
        delivered = False
        for admin_id in owner_ids:
            try:
                await bot.send_message(admin_id, note, parse_mode=ParseMode.HTML)
                delivered = True
            except (TelegramBadRequest, TelegramForbiddenError):
                pass  # the admin has not started this bot's chat yet, or has blocked it
        await message.answer("✅ نظر شما ارسال شد. ممنون از بازخورد شما!" if delivered else
                             "⚠️ نظر شما ثبت شد اما ارسال به ادمین انجام نشد.")

    # ------------------------------------------------------------ uploads
    @router.message(StateFilter(None), MEDIA, uploader)
    async def on_file(message: Message, bot: Any) -> None:
        user_id = message.from_user.id  # type: ignore[union-attr]
        incoming = extract(message)
        store = files()
        settings = await store.settings()  # needed for .language before any reply below
        if incoming is None:
            await message.reply(t("error.unsupported", settings.language))
            return
        if not await store.touch_user(user_id):
            await message.reply(t("error.banned", settings.language))
            return
        limiter.limit = service.config.uploads_per_minute
        if not limiter.allow(user_id):
            await message.reply(t("error.rate", settings.language))
            return
        status = await message.reply(t("bot.receiving", settings.language))
        try:
            result = await service.ingestor.ingest(bot, store, incoming, uploader_id=user_id,
                                                   is_owner=user_id in owner_ids)
        except IngestError as exc:
            key = ERROR_KEYS.get(exc.code, "error.storage")
            await _edit(bot, status, t(key, settings.language, **exc.info))
            return
        except Exception:
            logger.exception("File ingestion failed tenant=%s", tenant_id)
            await _edit(bot, status, t("error.storage", settings.language))
            return
        await store.touch_user(user_id, uploaded=True)
        deleted = False
        if settings.delete_original:
            try:
                deleted = bool(await message.delete())
            except (TelegramBadRequest, TelegramForbiddenError):
                deleted = False  # older than 48 h or not permitted: the file is stored anyway
        tg_url, web_url = await link_urls(service, bot, tenant_id, result.file, result.token)
        await _edit(bot, status, result_text(service, result.file, result.token, deleted_original=deleted,
                                             brand=settings.brand_name, tg_url=tg_url, web_url=web_url),
                    result_keyboard(service, result.file.id, result.token, tg_url=tg_url, web_url=web_url))

    @router.message(Command("files"), uploader)
    async def list_files(message: Message) -> None:
        user_id = message.from_user.id  # type: ignore[union-attr]
        records, total = await files().list_files(
            uploader_id=None if user_id in owner_ids else user_id, limit=10)
        if not records:
            await message.answer("📭 هنوز فایلی ذخیره نشده است. یک فایل بفرستید تا لینک بگیرید.")
            return
        lines = [f"🗂 آخرین فایل‌ها ({len(records)} از {total}):", ""]
        rows = []
        for r in records:
            lines.append(f"#{r.id} · {html.escape(r.name[:60])} · {human_size(r.size)} · ⬇️ {r.downloads}")
            rows.append([
                InlineKeyboardButton(text=f"🔁 لینک #{r.id}", callback_data=FilesCB(action="new", file_id=r.id).pack()),
                InlineKeyboardButton(text=f"🗑 #{r.id}", callback_data=FilesCB(action="ask", file_id=r.id).pack()),
            ])
        lines += ["", "مدیریت کامل (جست‌وجو، رمز، محدودیت دانلود): /panel"]
        await message.answer("\n".join(lines), parse_mode=ParseMode.HTML,
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.message(Command("panel"), owner)
    async def panel(message: Message) -> None:
        user_id = message.from_user.id  # type: ignore[union-attr]
        url = await service.issue_login_url(user_id=user_id, tenant_id=tenant_id)
        markup = None
        if service.config.telegram_url_buttons:
            markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🖥 ورود به پنل", url=url)]])
        await message.answer(
            "🖥 لینک ورود به پنل مدیریت فایل‌ها (یک‌بار مصرف، ۱۰ دقیقه اعتبار):\n"
            f"<code>{html.escape(url)}</code>\n\nاین لینک را برای کسی نفرستید.",
            parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)

    @router.callback_query(FilesCB.filter(), uploader)
    async def on_callback(callback: CallbackQuery, callback_data: FilesCB, bot: Any) -> None:
        user_id = callback.from_user.id
        record = await may_manage(user_id, callback_data.file_id)
        if record is None:
            await _answer(callback, "این فایل وجود ندارد یا حذف شده است.", alert=True)
            return
        message = callback.message if isinstance(callback.message, Message) else None
        if callback_data.action == "new":
            _link, token = await files().create_link(record.id, created_by=user_id)
            await _answer(callback, "لینک جدید ساخته شد.")
            if message is not None:
                tg_url, web_url = await link_urls(service, bot, tenant_id, record, token)
                await message.answer(f"🔗 لینک جدید برای <b>{html.escape(record.name)}</b>:\n\n"
                                     + links_text(tg_url=tg_url, web_url=web_url),
                                     parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        elif callback_data.action == "ask":
            await _answer(callback)
            if message is not None:
                await message.answer(
                    f"🗑 فایل <b>{html.escape(record.name)}</b> و همه‌ی لینک‌هایش حذف شود؟",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="✅ بله، حذف کن",
                                             callback_data=FilesCB(action="del", file_id=record.id).pack()),
                        InlineKeyboardButton(text="✖️ انصراف",
                                             callback_data=FilesCB(action="keep", file_id=record.id).pack()),
                    ]]))
        elif callback_data.action == "del":
            await service.delete_files(files(), [record.id], actor=f"user:{user_id}")
            await _answer(callback, "فایل حذف شد.")
            if message is not None:
                await _edit(bot, message, f"🗑 فایل #{record.id} حذف شد و لینک‌هایش دیگر کار نمی‌کنند.")
        else:
            await _answer(callback, "لغو شد.")
            if message is not None:
                await _edit(bot, message, "✖️ حذف لغو شد.")

    return router


async def _edit(bot: Any, message: Message, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Edits a message through ``bot`` (works for messages this bot just sent, too)."""
    try:
        await bot.edit_message_text(text=text, chat_id=message.chat.id, message_id=message.message_id,
                                    parse_mode=ParseMode.HTML, reply_markup=markup,
                                    disable_web_page_preview=True)
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc).lower():
            await bot.send_message(chat_id=message.chat.id, text=text, parse_mode=ParseMode.HTML,
                                   reply_markup=markup, disable_web_page_preview=True)


async def _answer(callback: CallbackQuery, text: str | None = None, *, alert: bool = False) -> None:
    try:
        await callback.answer(text, show_alert=alert)
    except TelegramBadRequest:
        pass
