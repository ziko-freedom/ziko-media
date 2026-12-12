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
from datetime import timedelta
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
from zikomedia.i18n import DEFAULT_LANGUAGE, privacy_text, t
from zikomedia.ingest import IngestError, extract
from zikomedia.ratelimit import SlidingWindow
from zikomedia.store import FileRecord, iso, verify_password

TOKEN_PATTERN = r"^[A-Za-z0-9_-]{20,64}$"


class Delivery(StatesGroup):
    password = State()
    comment = State()


class LinkSetup(StatesGroup):
    password = State()  # 1.7.0: owner/uploader types the password of a new link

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


class LinkCB(CallbackData, prefix="zl"):
    """1.7.0 per-file menu in Telegram (replaces /panel/files/<id> for links).
    action: menu | mk (days, limit) | pw | links | rv (link_id) | exp (days) | stats"""
    action: str
    file_id: int
    days: int = 0
    limit: int = 0
    link_id: int = 0


class ReportCB(CallbackData, prefix="zr"):
    """1.7.0 abuse reports in Telegram (replaces /panel/reports). action: page | an ACTIONS item."""
    action: str
    report_id: int = 0
    page: int = 0


REPORTS_PAGE = 5
LINK_DAYS = (1, 7, 30)
LINK_LIMITS = (1, 10, 100)
FILE_EXPIRY_DAYS = (7, 30, 0)  # 0 = never


def file_menu_keyboard(file_id: int, *, is_owner: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"⏳ لینک {n} روزه", callback_data=LinkCB(action="mk", file_id=file_id, days=n).pack())
         for n in LINK_DAYS],
        [InlineKeyboardButton(text=f"🔢 سقف {n} دانلود",
                              callback_data=LinkCB(action="mk", file_id=file_id, limit=n).pack())
         for n in LINK_LIMITS],
        [InlineKeyboardButton(text="🔒 لینک با رمز", callback_data=LinkCB(action="pw", file_id=file_id).pack()),
         InlineKeyboardButton(text="📋 لینک‌ها و ابطال", callback_data=LinkCB(action="links", file_id=file_id).pack())],
        [InlineKeyboardButton(text="📊 آمار", callback_data=LinkCB(action="stats", file_id=file_id).pack()),
         InlineKeyboardButton(text="🗑 حذف فایل", callback_data=FilesCB(action="ask", file_id=file_id).pack())],
    ]
    if is_owner:
        rows.insert(3, [InlineKeyboardButton(
            text="📅 انقضای فایل: " + (f"{n} روز" if n else "بدون انقضا"),
            callback_data=LinkCB(action="exp", file_id=file_id, days=n).pack()) for n in FILE_EXPIRY_DAYS])
    return InlineKeyboardMarkup(inline_keyboard=rows)


class DeleteMyDataCB(CallbackData, prefix="zdmd"):
    action: str  # yes | no


async def _collect_uploader_file_ids(store: Any, user_id: int) -> list[int]:
    """All active file ids this user uploaded to ``store``'s tenant, across every page --
    list_files() is paginated (default page 50), and a self-service deletion request must
    reach every one of a user's files, not just the first page."""
    ids: list[int] = []
    offset = 0
    while True:
        batch, total = await store.list_files(uploader_id=user_id, status="active", limit=200, offset=offset)
        ids.extend(record.id for record in batch)
        offset += len(batch)
        if not batch or offset >= total:
            return ids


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
    web = None
    tenant = service.for_tenant(tenant_id)
    settings = await tenant.settings()
    if (service.config.web_links and settings.web_limit_mb > 0 and file.web_downloadable
            and not await tenant.required_channels()):
        web = service.link_url(token)
    # The bot username cached at startup (same source as web.py), instead of a getMe round trip
    # per link; bot.me() only as a fallback before that cache is filled.
    tg_url = service.telegram_url(tenant_id, token)
    if tg_url is None:
        me = await bot.me()
        tg_url = telegram_link(me.username or "", token)
    return tg_url, web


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
        links_text(tg_url=tg_url, web_url=web_url),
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
    rows.append([InlineKeyboardButton(text="⚙️ مدیریت لینک (رمز، انقضا، سقف، ابطال)",
                                      callback_data=LinkCB(action="menu", file_id=file_id).pack())])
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
        current = provider()
        lang = (await current.for_tenant(tenant_id).settings()).language if current is not None else DEFAULT_LANGUAGE
        encrypted = bool(current and current.config.encrypt_blobs)
        await message.answer(privacy_text(lang, encrypted=encrypted), parse_mode=ParseMode.HTML)

    @router.message(Command("terms"))
    async def terms(message: Message) -> None:
        current = provider()
        lang = (await current.for_tenant(tenant_id).settings()).language if current is not None else DEFAULT_LANGUAGE
        await message.answer(t("legal.terms", lang), parse_mode=ParseMode.HTML)

    @router.message(Command("paysupport"))
    async def paysupport(message: Message) -> None:
        current = provider()
        lang = (await current.for_tenant(tenant_id).settings()).language if current is not None else DEFAULT_LANGUAGE
        # Manual card-to-card is OFF by default (ZM_ENABLE_MANUAL_PAYMENT kill switch, see
        # config.py::manual_payment_configured): this is now the default/expected state, since
        # Telegram's Bot Developer Terms of Service require Stars for digital goods, not a
        # direct bank transfer. No operator-identifying payment detail is shown here either way.
        manual = bool(current and current.config.manual_payment_configured)
        await message.answer(t("legal.paysupport.manual" if manual else "legal.paysupport.off", lang),
                             parse_mode=ParseMode.HTML)

    @router.message(Command("delete_my_data"))
    async def delete_my_data(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        current = provider()
        if current is None:
            await message.answer(t("bot.service_off", DEFAULT_LANGUAGE))
            return
        store = current.for_tenant(tenant_id)
        lang = (await store.settings()).language
        file_ids = await _collect_uploader_file_ids(store, user_id)
        if not file_ids:
            await message.answer(t("legal.delete_my_data.none", lang))
            return
        await message.answer(
            t("legal.delete_my_data.confirm", lang, count=len(file_ids)),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("legal.delete_my_data.yes", lang),
                                     callback_data=DeleteMyDataCB(action="yes").pack()),
                InlineKeyboardButton(text=t("legal.delete_my_data.no", lang),
                                     callback_data=DeleteMyDataCB(action="no").pack()),
            ]]))

    @router.callback_query(DeleteMyDataCB.filter())
    async def on_delete_my_data(callback: CallbackQuery, callback_data: DeleteMyDataCB, bot: Any) -> None:
        user_id = callback.from_user.id
        message = callback.message if isinstance(callback.message, Message) else None
        current = provider()
        if current is None:
            await _answer(callback, t("bot.service_off", DEFAULT_LANGUAGE), alert=True)
            return
        store = current.for_tenant(tenant_id)
        lang = (await store.settings()).language
        if callback_data.action != "yes":
            await _answer(callback, t("bot.cancelled", lang))
            if message is not None:
                await _edit(bot, message, t("bot.cancelled", lang))
            return
        file_ids = await _collect_uploader_file_ids(store, user_id)
        if file_ids:
            await current.delete_files(store, file_ids, actor=f"user:{user_id}")
        done_text = t("legal.delete_my_data.done", lang, count=len(file_ids))
        await _answer(callback, done_text)
        if message is not None:
            await _edit(bot, message, done_text)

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
        lines = [f"🗂 آخرین فایل‌ها ({len(records)} از {total}):",
                 "⚙️ = مدیریت لینک (رمز، انقضا، سقف دانلود، ابطال، آمار)"
                 + ("\n🚩 گزارش‌های تخلف: /reports · مسدودکردن: /ban شناسه" if user_id in owner_ids else ""), ""]
        rows = []
        for r in records:
            lines.append(f"#{r.id} · {html.escape(r.name[:60])} · {human_size(r.size)} · ⬇️ {r.downloads}")
            rows.append([
                InlineKeyboardButton(text=f"⚙️ #{r.id}", callback_data=LinkCB(action="menu", file_id=r.id).pack()),
                InlineKeyboardButton(text=f"🔁 لینک #{r.id}", callback_data=FilesCB(action="new", file_id=r.id).pack()),
                InlineKeyboardButton(text=f"🗑 #{r.id}", callback_data=FilesCB(action="ask", file_id=r.id).pack()),
            ])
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

    # ------------------------------------------------------------ 1.7.0: links in Telegram
    async def _send_new_link(message: Message | None, bot: Any, record: FileRecord, user_id: int, *,
                             days: int | None = None, limit: int | None = None,
                             password: str | None = None) -> str:
        try:
            link, token = await files().create_link(record.id, created_by=user_id, expires_days=days,
                                                    max_downloads=limit, password=password,
                                                    actor=f"tg:{user_id}")
        except ValueError as exc:
            return f"خطا: {exc}"
        if message is not None:
            tg_url, web_url = await link_urls(service, bot, tenant_id, record, token)
            parts = []
            if link.expires_at:
                parts.append("⏳ تا " + link.expires_at.replace("T", " ").removesuffix("Z") + " UTC")
            if link.max_downloads:
                parts.append(f"🔢 حداکثر {link.max_downloads} دانلود")
            if link.has_password:
                parts.append("🔒 با رمز")
            await message.answer(f"🔗 لینک #{link.id} برای <b>{html.escape(record.name)}</b>"
                                 + (" (" + "، ".join(parts) + ")" if parts else "") + ":\n\n"
                                 + links_text(tg_url=tg_url, web_url=web_url),
                                 parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return "لینک ساخته شد."

    @router.callback_query(LinkCB.filter(), uploader)
    async def on_link_menu(callback: CallbackQuery, callback_data: LinkCB, state: FSMContext, bot: Any) -> None:
        user_id = callback.from_user.id
        # Authorisation in the handler, not by hiding buttons: a forged callback for a file the
        # user may not manage (other uploader, other tenant, deleted) gets the same "not found".
        record = await may_manage(user_id, callback_data.file_id)
        if record is None:
            await _answer(callback, "این فایل وجود ندارد یا حذف شده است.", alert=True)
            return
        is_owner = user_id in owner_ids
        message = callback.message if isinstance(callback.message, Message) else None
        action = callback_data.action
        if action == "menu":
            await _answer(callback)
            if message is not None:
                expiry = (record.expires_at.replace("T", " ").removesuffix("Z") + " UTC"
                          if record.expires_at else "بدون انقضا")
                await message.answer(
                    f"⚙️ <b>{html.escape(record.name)}</b> (#{record.id})\n📦 {human_size(record.size)} · "
                    f"⬇️ {record.downloads} · ⏳ {expiry}\n\nیک گزینه را انتخاب کنید:",
                    parse_mode=ParseMode.HTML, reply_markup=file_menu_keyboard(record.id, is_owner=is_owner))
        elif action == "mk":
            days = callback_data.days if callback_data.days in LINK_DAYS else None
            limit = callback_data.limit if callback_data.limit in LINK_LIMITS else None
            await _answer(callback, await _send_new_link(message, bot, record, user_id, days=days, limit=limit))
        elif action == "pw":
            await state.set_state(LinkSetup.password)
            await state.update_data(file_id=record.id)
            await _answer(callback)
            if message is not None:
                await message.answer("🔒 رمز لینک را بفرستید (۴ تا ۱۲۸ کاراکتر). پیام شما بلافاصله حذف می‌شود.\n"
                                     "برای انصراف: /cancel", reply_markup=ForceReply(selective=True))
        elif action == "links":
            await _answer(callback)
            active = await files().list_links(file_id=record.id, active_only=True, limit=10)
            if message is not None:
                if not active:
                    await message.answer("📭 این فایل لینک فعالی ندارد.")
                    return
                lines = [f"📋 لینک‌های فعال #{record.id}:"]
                rows = []
                for link, _name in active:
                    info = [f"⬇️ {link.downloads}" + (f"/{link.max_downloads}" if link.max_downloads else "")]
                    if link.expires_at:
                        info.append("⏳ " + link.expires_at[:10])
                    if link.has_password:
                        info.append("🔒")
                    lines.append(f"#{link.id} · " + " · ".join(info))
                    rows.append([InlineKeyboardButton(
                        text=f"⛔ ابطال لینک #{link.id}",
                        callback_data=LinkCB(action="rv", file_id=record.id, link_id=link.id).pack())])
                await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        elif action == "rv":
            link = await files().get_link(callback_data.link_id)
            # The link must belong to THIS (already authorised) file, not just to this tenant.
            ok = link is not None and link.file_id == record.id and await files().revoke_link(
                link.id, actor=f"tg:{user_id}")
            await _answer(callback, "لینک باطل شد." if ok else "لینک پیدا نشد یا قبلاً باطل شده بود.")
            if ok and message is not None:
                await _edit(bot, message, f"⛔ لینک #{callback_data.link_id} باطل شد و دیگر کار نمی‌کند.")
        elif action == "exp":
            if not is_owner or callback_data.days not in FILE_EXPIRY_DAYS:
                await _answer(callback, "این کار فقط برای مالک ربات است.", alert=True)
                return
            value = min(callback_data.days, service.config.max_expiry_days)
            expires = iso(service.store.clock() + timedelta(days=value)) if value > 0 else None
            ok = await files().set_file_expiry(record.id, expires, actor=f"tg:{user_id}")
            await _answer(callback, ("انقضای فایل: " + (f"{value} روز دیگر" if value else "بدون انقضا"))
                          if ok else "فایل پیدا نشد.")
        elif action == "stats":
            await _answer(callback)
            links = await files().list_links(file_id=record.id, limit=1000)
            active = sum(1 for link, _ in links if link.revoked_at is None)
            likes, dislikes = await files().reaction_counts(record.id)
            if message is not None:
                await message.answer(f"📊 #{record.id}: ⬇️ {record.downloads} دانلود · 🔗 {len(links)} لینک "
                                     f"({active} فعال) · 👍 {likes} · 👎 {dislikes}")
        else:
            await _answer(callback, "درخواست نامعتبر بود.", alert=True)

    @router.message(StateFilter(LinkSetup.password), F.text)
    async def on_link_password(message: Message, state: FSMContext, bot: Any) -> None:
        user_id = message.from_user.id  # type: ignore[union-attr]
        text = message.text or ""
        data = await state.get_data()
        await state.clear()
        try:
            await message.delete()  # the password must not stay in the chat
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        if text.strip() == "/cancel":
            await message.answer("✖️ لغو شد.")
            return
        record = await may_manage(user_id, int(data.get("file_id", 0)))
        if record is None:
            await message.answer("این فایل وجود ندارد یا حذف شده است.")
            return
        result = await _send_new_link(message, bot, record, user_id, password=text)
        if result.startswith("خطا"):
            await message.answer("⚠️ رمز باید ۴ تا ۱۲۸ کاراکتر باشد. دوباره از منوی فایل امتحان کنید.")

    # ------------------------------------------------------------ 1.7.0: reports + users (owners)
    async def _reports_view(page: int) -> tuple[str, InlineKeyboardMarkup | None]:
        store = service.store
        total = await store.count_pending_reports(tenant_id=tenant_id)
        if total == 0:
            return "✅ هیچ گزارش تخلف در انتظاری وجود ندارد.", None
        pages = (total + REPORTS_PAGE - 1) // REPORTS_PAGE
        page = max(0, min(page, pages - 1))
        reports = await store.list_pending_reports(tenant_id=tenant_id, limit=REPORTS_PAGE,
                                                   offset=page * REPORTS_PAGE)
        lines = [f"🚩 گزارش‌های در انتظار: {total} (صفحه {page + 1} از {pages})", ""]
        rows: list[list[InlineKeyboardButton]] = []
        for r in reports:
            name = html.escape((r.file_name or f"#{r.file_id}")[:50])
            lines.append(f"<b>#{r.id}</b> · فایل #{r.file_id} {name}{' · ⏸ متوقف' if r.file_held else ''}\n"
                         f"   دلیل: {html.escape(r.reason[:40])}"
                         + (f" — {html.escape(r.detail[:120])}" if r.detail else ""))
            rows.append([
                InlineKeyboardButton(text=f"✅ #{r.id}", callback_data=ReportCB(action="resolve", report_id=r.id).pack()),
                InlineKeyboardButton(text="✖️ رد", callback_data=ReportCB(action="dismiss", report_id=r.id).pack()),
                InlineKeyboardButton(text="⛔ لینک", callback_data=ReportCB(action="disable_link", report_id=r.id).pack()),
            ])
            rows.append([
                InlineKeyboardButton(text="🗑 حذف فایل", callback_data=ReportCB(action="ask_delete", report_id=r.id).pack()),
                InlineKeyboardButton(text="♻️ آزادسازی فایل", callback_data=ReportCB(action="release", report_id=r.id).pack()),
            ])
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️ قبلی", callback_data=ReportCB(action="page", page=page - 1).pack()))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="بعدی ▶️", callback_data=ReportCB(action="page", page=page + 1).pack()))
        if nav:
            rows.append(nav)
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    @router.message(Command("reports"), owner)
    async def reports(message: Message) -> None:
        text, markup = await _reports_view(0)
        await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup)

    @router.callback_query(ReportCB.filter())
    async def on_report(callback: CallbackQuery, callback_data: ReportCB, bot: Any) -> None:
        user_id = callback.from_user.id
        if user_id not in owner_ids or provider() is None:  # checked here, not only by hiding /reports
            await _answer(callback, "این کار فقط برای مالک ربات است.", alert=True)
            return
        message = callback.message if isinstance(callback.message, Message) else None
        action = callback_data.action
        if action == "page":
            await _answer(callback)
        elif action == "ask_delete":
            await _answer(callback)
            if message is not None:
                await message.answer(f"🗑 فایل گزارش #{callback_data.report_id} و همه‌ی لینک‌هایش حذف شود؟",
                                     reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                         InlineKeyboardButton(text="✅ بله، حذف کن", callback_data=ReportCB(
                                             action="delete_file", report_id=callback_data.report_id).pack()),
                                         InlineKeyboardButton(text="✖️ انصراف", callback_data=ReportCB(
                                             action="page").pack())]]))
            return
        else:
            from zikomedia.moderation import apply_report_action
            result = await apply_report_action(service, tenant_id=tenant_id, report_id=callback_data.report_id,
                                               action=action, user_id=user_id)
            await _answer(callback, result)
        if message is not None:
            text, markup = await _reports_view(callback_data.page)
            await _edit(bot, message, text, markup)

    @router.message(Command("ban", "unban"), owner)
    async def ban(message: Message, command: CommandObject) -> None:
        user_id = message.from_user.id  # type: ignore[union-attr]
        arg = (command.args or "").strip()
        banned = command.command == "ban"
        if not arg.isdigit() or not 0 < int(arg) < 2**63:
            await message.answer(f"استفاده: /{command.command} <شناسه‌ی عددی کاربر>")
            return
        target = int(arg)
        if target in owner_ids:
            await message.answer("⚠️ مالک ربات را نمی‌توان مسدود کرد.")
            return
        await files().set_banned(target, banned, actor=f"tg:{user_id}")
        await message.answer(f"⛔ کاربر {target} مسدود شد." if banned else f"✅ کاربر {target} آزاد شد.")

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
