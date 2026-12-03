"""Child bot: owner panel on a reply keyboard, group upload, broadcast, stats, on/off.

The files router (zikomedia/bot.py) is included before this router and stores single uploads.
This router serves the owner's keyboard buttons, the group-upload and broadcast flows, /start
for every user, and the messages shown while the bot or the files service is off.
"""
from __future__ import annotations

import asyncio
import html
import logging
from typing import Any

from aiogram import F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup,
)

from zikomedia.numbers import is_int
from zikomedia.bot import MEDIA, human_size
from zikomedia.delivery import autodelete_label, links_text, telegram_link
from zikomedia.ingest import IngestError, extract

logger = logging.getLogger("zikomedia.child")

B_UPLOAD = "⬆️ آپلود فایل"
B_GROUP = "📂 آپلود گروهی"
B_STATS = "📊 مشاهده فایلها و آمار"
B_BROADCAST = "📢 ارسال پیام همگانی"
B_SETTINGS = "⚙️ تنظیمات"
B_POWER = "🚫 خاموش/روشن کردن ربات"
B_DONE = "✅ پایان آپلود گروهی"
B_CANCEL = "✖️ انصراف"
OWNER_BUTTONS = {B_UPLOAD, B_GROUP, B_STATS, B_BROADCAST, B_SETTINGS, B_POWER}
GROUP_LIMIT = 50
BROADCAST_DELAY = 0.05  # ~20 messages per second, under Telegram's limit

ERRORS = {
    "too_large": "❌ حجم فایل بیشتر از حد مجاز است (حداکثر {limit_mb} مگابایت).",
    "quota": "❌ فضای ذخیرهسازی ربات پر شده است.",
    "suspended": "⏸ سرویس فایل موقتاً خاموش است.",
    "telegram": "⚠️ دریافت فایل از تلگرام انجام نشد.",
    "storage": "⚠️ ذخیرهی فایل انجام نشد.",
    "empty": "❌ فایل خالی است.",
}


class Owner(StatesGroup):
    group = State()
    broadcast = State()
    confirm_broadcast = State()
    channel = State()


class SetCB(CallbackData, prefix="zs"):
    action: str  # home | protect | autodel | size | expiry | policy | original | channels | addch | rmch | set
    key: str = ""
    value: int = 0


AUTODELETE_CHOICES = (0, 30, 60, 300, 1800, 3600)
SIZE_CHOICES = (0, 20, 50, 100, 500, 2000)  # MB, 0 = unlimited
EXPIRY_CHOICES = (0, 1, 7, 30, 90, 365)  # days, 0 = never
PERUSER_CHOICES = (0, 50, 100, 500, 1000, 2000)  # MB, 0 = unlimited


def size_label(mb: int) -> str:
    return "نامحدود" if mb == 0 else (f"{mb // 1000} گیگ" if mb >= 1000 else f"{mb} مگ")


def expiry_label(days: int) -> str:
    return "بدون انقضا" if days == 0 else f"{days} روز"


def sbtn(text: str, action: str, key: str = "", value: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=SetCB(action=action, key=key, value=value).pack())


def owner_keyboard() -> ReplyKeyboardMarkup:
    rows = [[B_GROUP, B_UPLOAD], [B_BROADCAST, B_STATS], [B_SETTINGS, B_POWER]]
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=t) for t in row] for row in rows],
                               resize_keyboard=True, is_persistent=True)


def single_keyboard(*labels: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=t) for t in labels]], resize_keyboard=True)


def create_child_router(*, bot_id: int, owner_id: int, controller: Any) -> Router:
    router = Router(name=f"child-{bot_id}")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    is_owner = F.from_user.id == owner_id

    def service() -> Any:
        return controller.current() if controller is not None else None

    def files() -> Any:
        current = service()
        return current.for_tenant(bot_id) if current is not None else None

    async def bot_enabled() -> bool:
        store = files()
        return store is not None and (await store.settings()).enabled

    async def stats_text() -> str:
        store = files()
        if store is None:
            return "⏸ سرویس فایل خاموش است."
        usage = await store.usage()
        settings = await store.settings()
        banned = await store.count_users(banned=True)
        quota = settings.quota_mb * 1024 * 1024
        recent, total = await store.list_files(limit=5)
        lines = [
            "📊 <b>آمار کامل ربات</b>", "",
            f"👥 کاربران: {usage['users']:,} (فعال: {usage['users'] - banned:,})",
            f"🚫 مسدود: {banned:,}",
            f"📁 فایلها: {usage['files']:,}",
            f"⬇️ دانلودها: {usage['downloads']:,}",
            f"🔗 لینکهای فعال: {usage['links']:,}",
            f"📦 پهنای باند مصرفی: {human_size(usage['bandwidth'])}",
            f"💾 فضای سرور: {human_size(usage['stored'])}"
            + (f" از {settings.quota_mb:,} MB ({min(100, round(100 * usage['stored'] / quota))}%)"
               if quota else " (نامحدود)"),
            f"⚡️ وضعیت ربات: {'🟢 روشن' if settings.enabled else '🔴 خاموش'}",
        ]
        if recent:
            lines += ["", f"🗂 <b>آخرین فایلها</b> ({total:,}):"]
            lines += [f"#{r.id} · {html.escape(r.name[:40])} · {human_size(r.size)} · ⬇️ {r.downloads}"
                      for r in recent]
        lines += ["", "مدیریت کامل فایلها و لینکها: /files و پنل وب: /panel"]
        return "\n".join(lines)

    # ---------------------------------------------------------------- everyone
    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext) -> None:
        await state.clear()
        user_id = message.from_user.id if message.from_user else 0
        store = files()
        if store is not None:
            await store.touch_user(user_id)  # recorded for stats and broadcasts
        if user_id == owner_id:
            await message.answer("🏠 صفحه اصلی", reply_markup=owner_keyboard())
            return
        if store is None or not await bot_enabled():
            await message.answer("⏸ این ربات در حال حاضر خاموش است.")
            return
        settings = await store.settings()
        if settings.upload_policy == "everyone":
            await message.answer("📤 فایل خود را بفرستید تا لینک دانلود بگیرید.")
        else:
            await message.answer("👋 خوش آمدید. لینکهای دانلود این ربات را مستقیم باز کنید.")

    # ---------------------------------------------------------------- owner keyboard
    @router.message(StateFilter(None), is_owner, F.text == B_UPLOAD)
    async def upload_help(message: Message) -> None:
        await message.answer("⬆️ فایل را همینجا بفرستید (سند، ویدیو، صدا، عکس، استیکر، GIF).\n"
                             "بعد از ذخیره، لینک دانلود برایتان ارسال میشود.", reply_markup=owner_keyboard())

    @router.message(StateFilter(None), is_owner, F.text == B_STATS)
    async def stats(message: Message) -> None:
        await message.answer(await stats_text(), parse_mode=ParseMode.HTML, reply_markup=owner_keyboard())

    async def settings_view() -> tuple[str, InlineKeyboardMarkup]:
        store = files()
        s_ = await store.settings()
        channels = await store.required_channels()
        text = (
            "⚙️ <b>تنظیمات ربات</b>\n\n"
            f"🔒 عضویت اجباری: {len(channels)} کانال\n"
            f"🛡 ضد کپی (غیرقابل فوروارد/ذخیره): {'روشن' if s_.protect_content else 'خاموش'}\n"
            f"⏱ حذف خودکار فایل تحویلی: {autodelete_label(s_.autodelete_seconds)}\n"
            f"📦 سقف حجم هر فایل: {size_label(s_.max_file_mb)}\n"
            f"⏳ انقضای پیش‌فرض: {expiry_label(s_.default_expiry_days)}\n"
            f"📤 آپلود: {'همه کاربران' if s_.upload_policy == 'everyone' else 'فقط مالک'}\n"
            f"🧹 حذف پیام اصلی: {'بله' if s_.delete_original else 'خیر'}\n"
            + (f"👤 سهمیه‌ی هر کاربر: {size_label(s_.per_user_quota_mb)}\n" if s_.upload_policy == "everyone" else "")
            + "\n"
            "رمز و سقف دانلود هر لینک، کاربران و آمار کامل: /panel"
        )
        rows = [
            [sbtn(f"🔒 عضویت اجباری ({len(channels)})", "channels")],
            [sbtn(f"🛡 ضد کپی: {'روشن' if s_.protect_content else 'خاموش'}", "protect"),
             sbtn(f"⏱ حذف خودکار: {autodelete_label(s_.autodelete_seconds)}", "autodel")],
            [sbtn(f"📦 سقف حجم: {size_label(s_.max_file_mb)}", "size"),
             sbtn(f"⏳ انقضا: {expiry_label(s_.default_expiry_days)}", "expiry")],
            [sbtn(f"📤 آپلود: {'همه' if s_.upload_policy == 'everyone' else 'فقط مالک'}", "policy"),
             sbtn(f"🧹 حذف پیام اصلی: {'بله' if s_.delete_original else 'خیر'}", "original")],
        ]
        if s_.upload_policy == "everyone":
            rows.append([sbtn(f"👤 سهمیه‌ی هر کاربر: {size_label(s_.per_user_quota_mb)}", "peruser")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    def choices_view(key: str, values: tuple[int, ...], label: Any, title: str, current: int
                     ) -> tuple[str, InlineKeyboardMarkup]:
        buttons = [sbtn(("✅ " if v == current else "") + label(v), "set", key, v) for v in values]
        rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
        rows.append([sbtn("↩️ بازگشت", "home")])
        return title, InlineKeyboardMarkup(inline_keyboard=rows)

    async def channels_view() -> tuple[str, InlineKeyboardMarkup]:
        channels = await files().required_channels()
        lines = ["🔒 <b>عضویت اجباری</b>", "",
                 "کاربر قبل از دریافت فایل باید در این کانال‌ها عضو باشد.", ""]
        rows = []
        for c in channels:
            lines.append(f"• {html.escape(c['title'])}")
            rows.append([InlineKeyboardButton(text=f"↗️ {c['title'][:30]}", url=c["invite_url"]),
                         sbtn("🗑 حذف", "rmch", value=int(c["chat_id"]))])
        if not channels:
            lines.append("هنوز کانالی اضافه نشده است.")
        rows.append([sbtn("➕ افزودن کانال", "addch")])
        rows.append([sbtn("↩️ بازگشت", "home")])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    async def show(callback: CallbackQuery, view: tuple[str, InlineKeyboardMarkup], bot: Any) -> None:
        if not isinstance(callback.message, Message):
            return
        text, markup = view
        try:
            await bot.edit_message_text(text=text, chat_id=callback.message.chat.id,
                                        message_id=callback.message.message_id, parse_mode=ParseMode.HTML,
                                        reply_markup=markup, disable_web_page_preview=True)
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc).lower():
                await bot.send_message(callback.message.chat.id, text, parse_mode=ParseMode.HTML,
                                       reply_markup=markup, disable_web_page_preview=True)

    @router.message(StateFilter(None), is_owner, F.text == B_SETTINGS)
    async def settings_open(message: Message) -> None:
        if files() is None:
            await message.answer("⏸ سرویس فایل خاموش است.")
            return
        text, markup = await settings_view()
        await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup)

    @router.callback_query(SetCB.filter(), F.from_user.id == owner_id)
    async def settings_action(callback: CallbackQuery, callback_data: SetCB, state: FSMContext, bot: Any) -> None:
        store = files()
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass
        if store is None:
            return
        actor = f"owner:{owner_id}"
        s_ = await store.settings()
        action = callback_data.action
        if action == "protect":
            await store.update_settings(actor, protect_content=not s_.protect_content)
        elif action == "original":
            await store.update_settings(actor, delete_original=not s_.delete_original)
        elif action == "policy":
            await store.update_settings(actor, upload_policy="owner" if s_.upload_policy == "everyone" else "everyone")
        elif action == "autodel":
            await show(callback, choices_view("autodel", AUTODELETE_CHOICES, autodelete_label,
                                              "⏱ <b>حذف خودکار</b>\n\nفایل تحویلی بعد از این مدت از گفتگوی کاربر حذف می‌شود.",
                                              s_.autodelete_seconds), bot)
            return
        elif action == "size":
            await show(callback, choices_view("size", SIZE_CHOICES, size_label,
                                              "📦 <b>سقف حجم هر فایل</b>\n\nفایل‌های تا ۲۰ مگ لینک وب هم می‌گیرند؛ "
                                              "بزرگ‌ترها فقط داخل تلگرام تحویل داده می‌شوند.", s_.max_file_mb), bot)
            return
        elif action == "expiry":
            await show(callback, choices_view("expiry", EXPIRY_CHOICES, expiry_label,
                                              "⏳ <b>انقضای پیش‌فرض فایل‌های جدید</b>", s_.default_expiry_days), bot)
            return
        elif action == "peruser":
            await show(callback, choices_view("peruser", PERUSER_CHOICES, size_label,
                                              "👤 <b>سهمیه‌ی هر کاربر</b>\n\nسقف فضایی که هر کاربر غیرمالک "
                                              "می‌تواند روی سرور این ربات اشغال کند (وقتی آپلود برای همه باز است).",
                                              s_.per_user_quota_mb), bot)
            return
        elif action == "set":
            allowed = {"autodel": AUTODELETE_CHOICES, "size": SIZE_CHOICES, "expiry": EXPIRY_CHOICES,
                      "peruser": PERUSER_CHOICES}
            if callback_data.value in allowed.get(callback_data.key, ()):
                field = {"autodel": "autodelete_seconds", "size": "max_file_mb",
                         "expiry": "default_expiry_days", "peruser": "per_user_quota_mb"}[callback_data.key]
                await store.update_settings(actor, **{field: callback_data.value or (None if field == "max_file_mb" else 0)})
        elif action == "channels":
            await show(callback, await channels_view(), bot)
            return
        elif action == "rmch":
            await store.remove_required_channel(callback_data.value, actor=actor)
            await show(callback, await channels_view(), bot)
            return
        elif action == "addch":
            await state.set_state(Owner.channel)
            if isinstance(callback.message, Message):
                await bot.send_message(
                    callback.message.chat.id,
                    "➕ <b>افزودن کانال</b>\n\n"
                    "۱. این ربات را در کانال <b>ادمین</b> کنید (برای بررسی عضویت لازم است).\n"
                    "۲. یوزرنیم کانال (مثل <code>@mychannel</code>) را بفرستید، یا یک پیام از کانال را فوروارد کنید.",
                    parse_mode=ParseMode.HTML, reply_markup=single_keyboard(B_CANCEL))
            return
        await show(callback, await settings_view(), bot)

    @router.message(Owner.channel, F.text == B_CANCEL)
    async def channel_cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("✖️ لغو شد.", reply_markup=owner_keyboard())

    @router.message(Owner.channel)
    async def channel_add(message: Message, state: FSMContext, bot: Any) -> None:
        store = files()
        if store is None:
            await state.clear()
            await message.answer("⏸ سرویس فایل خاموش است.", reply_markup=owner_keyboard())
            return
        origin = getattr(message, "forward_origin", None)
        ref: Any = None
        if origin is not None and getattr(origin, "chat", None) is not None:
            ref = origin.chat.id
        elif message.text:
            text = message.text.strip().removeprefix("https://t.me/").removeprefix("t.me/")
            if is_int(text):
                ref = int(text)
            elif text:
                ref = text if text.startswith("@") else "@" + text
        if ref is None:
            await message.answer("یوزرنیم کانال را بفرستید یا یک پیام از کانال فوروارد کنید.")
            return
        try:
            chat = await bot.get_chat(ref)
            me = await bot.me()
            member = await bot.get_chat_member(chat.id, me.id)
        except (TelegramBadRequest, TelegramForbiddenError):
            await message.answer("❌ کانال پیدا نشد یا ربات به آن دسترسی ندارد. اول ربات را ادمین کانال کنید.")
            return
        if str(getattr(member, "status", "")).split(".")[-1].lower() not in {"administrator", "creator"}:
            await message.answer("❌ ربات در این کانال ادمین نیست. اول ربات را ادمین کنید و دوباره بفرستید.")
            return
        invite = f"https://t.me/{chat.username}" if chat.username else getattr(chat, "invite_link", None)
        if not invite:
            try:
                invite = (await bot.create_chat_invite_link(chat.id)).invite_link
            except (TelegramBadRequest, TelegramForbiddenError):
                await message.answer("❌ ساخت لینک دعوت ممکن نشد؛ به ربات اجازه‌ی «دعوت کاربران» بدهید.")
                return
        try:
            await store.add_required_channel(chat_id=chat.id, title=chat.title or str(chat.id),
                                             invite_url=invite, actor=f"owner:{owner_id}")
        except ValueError:
            await message.answer("❌ حداکثر ۵ کانال می‌توانید اضافه کنید.")
            return
        await state.clear()
        await message.answer(f"✅ کانال «{html.escape(chat.title or str(chat.id))}» اضافه شد.",
                             parse_mode=ParseMode.HTML, reply_markup=owner_keyboard())
        text, markup = await channels_view()
        await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)

    @router.message(StateFilter(None), is_owner, F.text == B_POWER)
    async def power(message: Message) -> None:
        store = files()
        if store is None:
            await message.answer("⏸ سرویس فایل توسط مدیر پلتفرم خاموش است.")
            return
        enabled = not (await store.settings()).enabled
        await store.update_settings(f"owner:{owner_id}", enabled=enabled)
        await message.answer(
            "🟢 ربات روشن شد؛ کاربران دوباره میتوانند از آن استفاده کنند." if enabled else
            "🔴 ربات خاموش شد؛ لینکهای قبلی کار میکنند اما آپلود و پاسخ به کاربران متوقف شد.",
            reply_markup=owner_keyboard())

    # ---------------------------------------------------------------- group upload
    @router.message(StateFilter(None), is_owner, F.text == B_GROUP)
    async def group_start(message: Message, state: FSMContext) -> None:
        if files() is None:
            await message.answer("⏸ سرویس فایل خاموش است.")
            return
        await state.set_state(Owner.group)
        await state.update_data(links=[])
        await message.answer(f"📂 <b>آپلود گروهی</b>\n\nفایلها را پشت سر هم بفرستید (حداکثر {GROUP_LIMIT}).\n"
                             f"در پایان «{B_DONE}» را بزنید تا فهرست همهی لینکها را بگیرید.",
                             parse_mode=ParseMode.HTML, reply_markup=single_keyboard(B_DONE, B_CANCEL))

    @router.message(Owner.group, MEDIA)
    async def group_file(message: Message, state: FSMContext, bot: Any) -> None:
        current, store = service(), files()
        incoming = extract(message)
        data = await state.get_data()
        links: list[list[str]] = data.get("links", [])
        if current is None or store is None or incoming is None:
            await message.reply("❌ این فایل ذخیره نشد.")
            return
        if len(links) >= GROUP_LIMIT:
            await message.reply(f"❌ حداکثر {GROUP_LIMIT} فایل؛ «{B_DONE}» را بزنید.")
            return
        try:
            result = await current.ingestor.ingest(bot, store, incoming, uploader_id=owner_id)
        except IngestError as exc:
            await message.reply(ERRORS.get(exc.code, ERRORS["storage"]).format(**exc.info))
            return
        links.append([result.file.id, result.file.name, result.file.size, int(result.file.web_downloadable)])
        await state.update_data(links=links)
        if (await store.settings()).delete_original:
            try:
                await message.delete()
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
        await bot.send_message(message.chat.id, f"✅ {len(links)}. {html.escape(result.file.name[:50])}",
                               parse_mode=ParseMode.HTML)

    @router.message(Owner.group, F.text == B_DONE)
    async def group_done(message: Message, state: FSMContext, bot: Any) -> None:
        items = (await state.get_data()).get("links", [])
        await state.clear()
        current, store = service(), files()
        if not items or current is None or store is None:
            await message.answer("📭 فایلی ارسال نشد.", reply_markup=owner_keyboard())
            return
        _link, token = await store.create_bundle_link([int(i[0]) for i in items], created_by=owner_id)
        me = await bot.me()
        web_url = None
        settings_now = await store.settings()
        if settings_now.web_limit_mb > 0 and all(int(i[3]) for i in items) and not await store.required_channels():
            web_url = current.link_url(token)
        total = sum(int(i[2]) for i in items)
        lines = [f"📂 <b>{len(items)} فایل ذخیره شد</b> ({human_size(total)})", "",
                 "همه‌ی فایل‌ها با <b>یک لینک</b> تحویل داده می‌شوند:", "",
                 links_text(tg_url=telegram_link(me.username or "", token), web_url=web_url), ""]
        lines += [f"{n}. {html.escape(str(i[1])[:50])}" for n, i in enumerate(items, 1)]
        text = "\n".join(lines)
        for start in range(0, len(text), 3800):  # Telegram message limit is 4096
            await message.answer(text[start:start + 3800], parse_mode=ParseMode.HTML,
                                 disable_web_page_preview=True)
        await message.answer("🏠 صفحه اصلی", reply_markup=owner_keyboard())

    @router.message(Owner.group, F.text == B_CANCEL)
    @router.message(Owner.broadcast, F.text == B_CANCEL)
    @router.message(Owner.confirm_broadcast, F.text == B_CANCEL)
    async def cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("✖️ لغو شد.", reply_markup=owner_keyboard())

    @router.message(Owner.group)
    async def group_other(message: Message) -> None:
        await message.answer(f"فایل بفرستید یا «{B_DONE}» را بزنید.")

    # ---------------------------------------------------------------- broadcast
    @router.message(StateFilter(None), is_owner, F.text == B_BROADCAST)
    async def broadcast_start(message: Message, state: FSMContext) -> None:
        store = files()
        if store is None:
            await message.answer("⏸ سرویس فایل خاموش است.")
            return
        count = await store.count_users(banned=False, exclude=owner_id)
        if count == 0:
            await message.answer("📭 هنوز کاربری ربات را استارت نکرده است.", reply_markup=owner_keyboard())
            return
        await state.set_state(Owner.broadcast)
        await message.answer(f"📢 پیام همگانی برای <b>{count:,}</b> کاربر.\n\n"
                             "پیام را بفرستید (متن، عکس، ویدیو یا هر پیام دیگری؛ همانطور که هست کپی میشود).",
                             parse_mode=ParseMode.HTML, reply_markup=single_keyboard(B_CANCEL))

    @router.message(Owner.broadcast)
    async def broadcast_preview(message: Message, state: FSMContext) -> None:
        await state.set_state(Owner.confirm_broadcast)
        await state.update_data(source=message.message_id)
        await message.answer("ارسال شود؟", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ ارسال", callback_data=f"zmb:send:{bot_id}"),
            InlineKeyboardButton(text="✖️ انصراف", callback_data=f"zmb:cancel:{bot_id}")]]))

    @router.callback_query(Owner.confirm_broadcast, F.from_user.id == owner_id, F.data.startswith("zmb:"))
    async def broadcast_confirm(callback: Any, state: FSMContext, bot: Any) -> None:
        source = (await state.get_data()).get("source")
        await state.clear()
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass
        chat_id = callback.message.chat.id if callback.message else owner_id
        if not callback.data.startswith("zmb:send") or source is None:
            await bot.send_message(chat_id, "✖️ ارسال لغو شد.", reply_markup=owner_keyboard())
            return
        store = files()
        if store is None:
            await bot.send_message(chat_id, "⏸ سرویس فایل خاموش است.", reply_markup=owner_keyboard())
            return
        targets = await store.broadcast_targets(exclude=owner_id)
        await bot.send_message(chat_id, f"⏳ در حال ارسال به {len(targets):,} کاربر…")
        sent = failed = 0
        for user_id in targets:
            try:
                await bot.copy_message(chat_id=user_id, from_chat_id=chat_id, message_id=source)
                sent += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
                try:
                    await bot.copy_message(chat_id=user_id, from_chat_id=chat_id, message_id=source)
                    sent += 1
                except Exception:  # noqa: BLE001 - counted, never stops the broadcast
                    failed += 1
            except Exception:  # blocked the bot, deleted account, ...
                failed += 1
            await asyncio.sleep(BROADCAST_DELAY)
        await store.audit(f"owner:{owner_id}", "broadcast", "", f"sent={sent} failed={failed}")
        await bot.send_message(chat_id, f"📢 ارسال تمام شد.\n✅ موفق: {sent:,}\n❌ ناموفق: {failed:,}",
                               reply_markup=owner_keyboard())

    # ---------------------------------------------------------------- fallbacks
    @router.message(Command("files", "panel"))
    async def unavailable(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if service() is None:
            await message.answer("⏸ سرویس فایل موقتاً خاموش است.")
        elif user_id != owner_id:
            await message.answer("این دستور فقط برای مالک ربات است.")

    @router.message(StateFilter(None), MEDIA)
    async def refused_upload(message: Message) -> None:
        # Reached only when the files router did not take the upload.
        user_id = message.from_user.id if message.from_user else 0
        if service() is None:
            await message.answer("⏸ سرویس فایل موقتاً خاموش است؛ فایل ذخیره نشد.")
        elif user_id == owner_id:
            await message.answer(f"🔴 ربات خاموش است. با «{B_POWER}» روشنش کنید.", reply_markup=owner_keyboard())
        elif not await bot_enabled():
            await message.answer("⏸ این ربات در حال حاضر خاموش است.")
        else:
            await message.answer("⛔️ در این ربات فقط مالک میتواند فایل آپلود کند.")

    @router.message(StateFilter(None), is_owner)
    async def owner_other(message: Message) -> None:
        await message.answer("🏠 صفحه اصلی", reply_markup=owner_keyboard())

    return router
