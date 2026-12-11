"""Delivering stored files inside Telegram: t.me/<bot>?start=<token>.

The bot sends the file itself (by its Telegram file_id), so there is no 20 MB limit and no server
bandwidth. Before sending it checks the forced-join channels, honours copy protection and
schedules the automatic deletion of the delivered messages.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
from typing import Any

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from zikomedia.i18n import t
from zikomedia.store import FileRecord

logger = logging.getLogger("zikomedia.delivery")

# link/file state -> i18n key (zikomedia/i18n.py)
STATE_KEYS = {
    "not_found": "state.not_found",
    "revoked": "state.revoked",
    "deleted": "state.deleted",
    "expired": "state.expired",
    "exhausted": "state.exhausted",
    "suspended": "state.suspended",
    "banned": "state.banned",
    "held": "state.held",
}
JOINED = {"creator", "administrator", "member"}
SENDERS = {  # kind -> (bot method, argument name)
    "document": ("send_document", "document"), "video": ("send_video", "video"),
    "audio": ("send_audio", "audio"), "voice": ("send_voice", "voice"),
    "animation": ("send_animation", "animation"), "video_note": ("send_video_note", "video_note"),
    "photo": ("send_photo", "photo"),
    "sticker": ("send_sticker", "sticker"),
}
SEND_DELAY = 0.06  # stay under Telegram's per-chat rate for bundles


class JoinCB(CallbackData, prefix="zj"):
    token: str


class ReactCB(CallbackData, prefix="zr"):
    file_id: int
    kind: str  # like | dislike


class ViewDeleteCB(CallbackData, prefix="zvd"):
    file_id: int
    action: str  # ask | yes | no


class CommentCB(CallbackData, prefix="zc"):
    file_id: int


def telegram_link(username: str, token: str) -> str:
    return f"https://t.me/{username}?start={token}"


def autodelete_label(seconds: int) -> str:
    if seconds <= 0:
        return "خاموش"
    if seconds < 60:
        return f"{seconds} ثانیه"
    if seconds < 3600:
        return f"{seconds // 60} دقیقه"
    return f"{seconds // 3600} ساعت"


def view_panel_text(views: int) -> str:
    return f"👀 تعداد بازدید: {views:,}"


def view_panel_keyboard(file_id: int, *, likes: int, dislikes: int) -> InlineKeyboardMarkup:
    """Delete / like-dislike / send-comment panel shown under a delivered file. ``file_id`` is
    the link's nominal file: for a bundle, every item in it shares this one panel (same as the
    existing download-count attribution inside Telegram delivery)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 حذف", callback_data=ViewDeleteCB(file_id=file_id, action="ask").pack())],
        [InlineKeyboardButton(text=f"{likes:,} like", callback_data=ReactCB(file_id=file_id, kind="like").pack()),
         InlineKeyboardButton(text=f"{dislikes:,} dislike",
                              callback_data=ReactCB(file_id=file_id, kind="dislike").pack())],
        [InlineKeyboardButton(text="💬 ارسال نظر", callback_data=CommentCB(file_id=file_id).pack())],
    ])


async def missing_channels(bot: Any, channels: list[dict[str, Any]], user_id: int) -> list[dict[str, Any]]:
    """Channels the user has not joined. A channel the bot can no longer check never blocks users."""
    missing = []
    for channel in channels:
        try:
            member = await bot.get_chat_member(chat_id=channel["chat_id"], user_id=user_id)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            logger.warning("Cannot check channel membership chat=%s error=%s", channel["chat_id"],
                           type(exc).__name__)
            continue
        status = str(getattr(member, "status", ""))
        status = status.split(".")[-1].lower()
        if status in JOINED or (status == "restricted" and getattr(member, "is_member", False)):
            continue
        missing.append(channel)
    return missing


def join_keyboard(channels: list[dict[str, Any]], token: str, lang: str = "fa") -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=t("delivery.join_button", lang, title=c["title"][:40]),
                                  url=c["invite_url"])] for c in channels]
    rows.append([InlineKeyboardButton(text=t("delivery.joined_button", lang),
                                      callback_data=JoinCB(token=token).pack())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_item(bot: Any, service: Any, chat_id: int, file: FileRecord, *, protect: bool) -> int:
    """Sends one stored file; returns the message id."""
    method, argument = SENDERS.get(file.kind, SENDERS["document"])
    source: Any = file.tg_file_id
    if not source:  # files stored before Telegram copies were kept
        method, argument = SENDERS["document"]
        # Through the backend's own telegram_input(), not a local path built here: a non-local
        # backend (if one is ever added) decides for itself how to hand Telegram a readable file.
        source = service.backend.telegram_input(file.storage_key, file.name)
    kwargs: dict[str, Any] = {"chat_id": chat_id, argument: source, "protect_content": protect}
    # No caption for kinds Telegram does not support one on, and for a name we made up ourselves
    # (photo/voice/sticker/...): showing it back to the recipient (e.g. "file_AgADn...") is noise.
    if method not in ("send_video_note", "send_sticker") and not file.auto_named:
        kwargs["caption"] = file.name[:1000]
    for attempt in range(2):
        try:
            message = await getattr(bot, method)(**kwargs)
            return int(message.message_id)
        except TelegramRetryAfter as exc:
            if attempt:
                raise
            await asyncio.sleep(exc.retry_after + 1)
    raise RuntimeError("unreachable")


def client_tag(service: Any, user_id: int) -> str:
    return "tg:" + hmac.new(service.config.secret_key, f"tg:{user_id}".encode(), hashlib.sha256).hexdigest()[:13]


async def deliver(bot: Any, service: Any, *, tenant_id: int, chat_id: int, user_id: int, token: str,
                  password_ok: bool = False) -> str:
    """Delivers the files of ``token`` in Telegram. Returns ok, join, password, banned or a link state."""
    files = service.for_tenant(tenant_id)
    settings = await files.settings()  # fetched early: .language is needed for every reply below
    if not await files.touch_user(user_id):
        await bot.send_message(chat_id, t(STATE_KEYS["banned"], settings.language))
        return "banned"
    view = await service.store.resolve_link(token)
    if view.link is None or view.link.tenant_id != tenant_id:  # a link of another bot is unknown here
        await bot.send_message(chat_id, t(STATE_KEYS["not_found"], settings.language))
        return "not_found"
    if view.state != "ok":
        key = STATE_KEYS.get(view.state, STATE_KEYS["not_found"])
        await bot.send_message(chat_id, t(key, settings.language))
        return view.state
    channels = await files.required_channels()
    missing = await missing_channels(bot, channels, user_id) if channels else []
    if missing:
        await bot.send_message(chat_id, "🔒 برای دریافت فایل، اول در این کانال‌ها عضو شوید و بعد «✅ عضو شدم» را بزنید:",
                               reply_markup=join_keyboard(missing, token, settings.language))
        return "join"
    if view.password_hash and not password_ok:
        await bot.send_message(chat_id, "🔒 این لینک رمز دارد. رمز را بفرستید (انصراف: /cancel).")
        return "password"
    if not await service.store.start_download(view.link.id):
        await bot.send_message(chat_id, t(STATE_KEYS["exhausted"], settings.language))
        return "exhausted"
    sent: list[int] = []
    total = 0
    for item in view.items:
        try:
            sent.append(await send_item(bot, service, chat_id, item, protect=settings.protect_content))
            total += item.size
        except Exception as exc:  # one broken item must not stop the rest
            logger.warning("Delivery failed tenant=%s file=%s error=%s", tenant_id, item.id, type(exc).__name__)
        if len(view.items) > 1:
            await asyncio.sleep(SEND_DELAY)
    if not sent:
        await bot.send_message(chat_id, "⚠️ ارسال فایل انجام نشد. کمی بعد دوباره امتحان کنید.")
    await service.store.finish_download(link=view.link, client=client_tag(service, user_id), sent=total,
                                        status="telegram" if sent else "failed")
    if sent and settings.autodelete_seconds:
        note = await bot.send_message(
            chat_id, f"⏱ این {'فایل' if len(sent) == 1 else 'فایل‌ها'} تا {autodelete_label(settings.autodelete_seconds)} "
                     "دیگر خودکار حذف می‌شود.")
        await files.schedule_deletes(chat_id, [*sent, note.message_id], settings.autodelete_seconds)
    if sent:
        # The link's nominal file: for a bundle every item shares this one panel, matching the
        # existing download-count attribution for bundles inside Telegram delivery.
        nominal = await files.get_file(view.link.file_id) or view.items[0]
        likes, dislikes = await files.reaction_counts(nominal.id)
        await bot.send_message(chat_id, view_panel_text(nominal.downloads),
                               reply_markup=view_panel_keyboard(nominal.id, likes=likes, dislikes=dislikes))
    return "ok" if sent else "failed"


async def delete_sweeper(provider: Any, bot: Any, tenant_id: int, *, interval: float = 10.0) -> None:
    """Deletes delivered messages whose time is up. Runs as long as the bot polls."""
    while True:
        try:
            service = provider()
            if service is not None:
                files = service.for_tenant(tenant_id)
                due = await files.due_deletes()
                for _row, chat_id, message_id in due:
                    try:
                        await bot.delete_message(chat_id=chat_id, message_id=message_id)
                    except (TelegramBadRequest, TelegramForbiddenError):
                        pass  # already deleted by the user, or older than 48 hours
                await files.forget_deletes(row for row, _c, _m in due)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Delete sweeper failed tenant=%s", tenant_id)
        await asyncio.sleep(interval)


def links_text(*, tg_url: str, web_url: str | None) -> str:
    lines = ["📥 لینک دریافت در تلگرام:", f"<code>{html.escape(tg_url)}</code>"]
    if web_url:
        lines += ["", "🌐 لینک دانلود مستقیم:", f"<code>{html.escape(web_url)}</code>"]
    return "\n".join(lines)
