"""Master bot: set up and manage ZIKO Media entirely from Telegram (no shell commands).

Entry points (platform admins only, private chat): /files_setup, and the "📁 فایل و لینک" button
in the master main menu. A step-by-step wizard asks for the public address, the file size limit,
the default expiry and the per-bot quota, applies them live and checks that the address reaches
this server. Every value can also be changed later from the same screen.
"""
from __future__ import annotations

import html
import logging
from typing import Any
from urllib.parse import urlsplit

from aiogram import F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from zikomedia.numbers import is_uint, parse_uint

logger = logging.getLogger("zikomedia.setup")

HOME_CB = "zfs:home"
SIZE_CHOICES = (0, 5, 10, 20)  # 0 = Telegram only (no web links are ever created)
EXPIRY_CHOICES = (1, 7, 30, 90, 365, 0)
QUOTA_CHOICES = (512, 1024, 2048, 5120, 10240, 0)  # 0 = unlimited
KEYS = {"size": "ZM_MAX_MB", "expiry": "ZM_DEFAULT_EXPIRY_DAYS",
        "quota": "ZM_TENANT_QUOTA_MB"}
WIZARD_NEXT = {"size": "expiry", "expiry": "quota", "quota": "review"}


class SetupCB(CallbackData, prefix="zfs"):
    action: str  # home | wizard | toggle | url | pick | set | check | panel | apply
    key: str = ""
    value: int = 0
    wiz: int = 0


class SetupStates(StatesGroup):
    url = State()


def normalize_url(text: str) -> tuple[str | None, str | None]:
    """(https base URL, None) or (None, Persian reason)."""
    value = text.strip().rstrip("/")
    if not value:
        return None, "آدرس خالی است."
    if "://" not in value:
        value = "https://" + value
    parts = urlsplit(value)
    if parts.scheme != "https":
        return None, "آدرس باید با https شروع شود (تلگرام و مرورگرها لینک امن میخواهند)."
    host = (parts.hostname or "").lower()
    if not host or "." not in host or host in {"localhost"} or is_uint(host.replace(".", "")):
        return None, "یک دامنه وارد کنید، مثل <code>files.example.com</code> (آدرس IP یا localhost قبول نیست)."
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username or parts.password:
        return None, "فقط دامنه را بفرستید، بدون مسیر یا پارامتر."
    port = f":{parts.port}" if parts.port and parts.port != 443 else ""
    return f"https://{host}{port}", None


def quota_text(mb: int) -> str:
    return "نامحدود" if mb == 0 else f"{mb:,} MB"


def size_label(mb: int) -> str:
    return "فقط تلگرام (بدون لینک وب)" if mb == 0 else f"{mb} MB"


def expiry_label(days: int) -> str:
    return "بدون انقضا" if days == 0 else f"{days} روز"


def button(text: str, action: str, *, key: str = "", value: int = 0, wiz: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=SetupCB(action=action, key=key, value=value,
                                                                 wiz=wiz).pack())


async def probe(url: str) -> tuple[bool, str]:
    """Is ``url`` served by THIS ZIKO Media server? (via its public address, like users do)."""
    import aiohttp
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{url}/healthz", allow_redirects=False) as response:
                body = (await response.text())[:100]
                if response.status == 200 and body.startswith("ziko-media"):
                    return True, "آدرس عمومی به همین سرور میرسد و HTTPS معتبر است."
                return False, (f"آدرس پاسخ داد (HTTP {response.status}) اما پاسخ از ZIKO Media نیست؛ "
                               "پروکسی معکوس هنوز به 127.0.0.1:8095 وصل نشده است.")
    except aiohttp.ClientConnectorCertificateError:
        return False, "گواهی HTTPS این دامنه معتبر نیست (هنوز صادر نشده یا اشتباه است)."
    except aiohttp.ClientConnectorError:
        return False, "به این دامنه وصل نشد: رکورد DNS، باز بودن پورت 443 یا پروکسی معکوس را بررسی کنید."
    except TimeoutError:
        return False, "پاسخی نیامد (۱۰ ثانیه): احتمالاً پورت 443 در فایروال/Security Group بسته است."
    except Exception as exc:  # noqa: BLE001 - shown to the admin as a diagnosis, never raised
        return False, f"بررسی ناموفق بود ({type(exc).__name__})."


def create_setup_router(controller: Any) -> Router:
    admin_ids = controller.admin_ids
    router = Router(name="files-setup")
    router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user.id.in_(admin_ids))
    router.callback_query.filter(F.from_user.id.in_(admin_ids))

    def size_choices() -> tuple[int, ...]:
        """Web limits: up to 20 MB on the Telegram cloud, up to 2000 MB with a local Bot API server."""
        return SIZE_CHOICES + ((100, 500, 2000) if current("ZM_BOT_API_URL") else ())

    def current(key: str, default: str = "") -> str:
        return controller.values().get(key, default)

    def number(key: str, default: int) -> int:
        raw = current(key, str(default)).strip()
        return parse_uint(raw, default)

    def home_view() -> tuple[str, InlineKeyboardMarkup]:
        running = controller.current() is not None
        enabled = current("ZM_ENABLED", "0") == "1"
        url = current("ZM_PUBLIC_URL")
        if running:
            state = "🟢 فعال"
        elif enabled and controller.last_error:
            state = "🔴 خطا"
        else:
            state = "⚪️ خاموش"
        lines = [
            "📁 <b>ZIKO Media — فایل و لینک دانلود</b>", "",
            f"وضعیت: {state}",
            f"🌐 آدرس عمومی: {f'<code>{html.escape(url)}</code>' if url else '— تنظیم نشده'}",
            f"📦 سقف لینک وب: {size_label(number('ZM_MAX_MB', 20))}"
            + ("" if number("ZM_MAX_MB", 20) == 0 else " (بزرگ‌ترها در تلگرام)"),
            f"⏳ انقضای پیشفرض: {expiry_label(number('ZM_DEFAULT_EXPIRY_DAYS', 30))}",
            f"💾 سهمیه هر ربات: {quota_text(number('ZM_TENANT_QUOTA_MB', 2048))}",
        ]
        if controller.last_error:
            lines += ["", f"⚠️ {html.escape(controller.last_error)}"]
        if not url:
            lines += ["", "برای شروع «🚀 راهاندازی مرحلهای» را بزنید."]
        rows = [[button("🚀 راهاندازی مرحلهای", "wizard")]]
        if url:
            rows.append([button("🔴 خاموش کردن" if enabled else "🟢 روشن کردن", "toggle")])
        rows += [
            [button("🌐 آدرس عمومی", "url"), button("📦 سقف لینک وب", "pick", key="size")],
            [button("⏳ انقضا", "pick", key="expiry"), button("💾 سهمیه", "pick", key="quota")],
        ]
        if url:
            rows.append([button("🩺 بررسی اتصال", "check")])
        if running:
            rows.append([button("🖥 ورود به پنل وب", "panel")])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    def picker(key: str, wiz: int) -> tuple[str, InlineKeyboardMarkup]:
        step = {"size": "۲", "expiry": "۳", "quota": "۴"}[key]
        prefix = f"مرحله {step} از ۵\n\n" if wiz else ""
        if key == "size":
            text = (prefix + "📦 <b>سقف لینک وب</b>\n\nفایل‌های تا این حجم روی سرور ذخیره می‌شوند و لینک دانلود وب "
                    "هم می‌گیرند. فایل‌های بزرگ‌تر بدون محدودیت حجم، داخل تلگرام تحویل داده می‌شوند.\n\n"
                    "گزینه‌ی «فقط تلگرام» یعنی هیچ فایلی روی سرور ذخیره نمی‌شود و لینک وب هم ساخته نمی‌شود؛ "
                    "همه چیز مستقیم در تلگرام ارسال می‌شود.")
            choices = [(size_label(v), v) for v in size_choices()]
        elif key == "expiry":
            text = prefix + "⏳ <b>انقضای پیشفرض فایلهای جدید</b>\n\nبعد از این مدت فایل و لینکهایش خودکار پاک میشوند."
            choices = [(expiry_label(v), v) for v in EXPIRY_CHOICES]
        else:
            text = prefix + "💾 <b>سهمیهی فضای هر ربات</b>\n\nهر ربات زیرمجموعه فضای جداگانه دارد."
            choices = [("نامحدود" if v == 0 else f"{v // 1024} GB" if v >= 1024 else f"{v} MB", v) for v in QUOTA_CHOICES]
        current_value = number(KEYS[key], -1)
        buttons = [button(("✅ " if v == current_value else "") + label, "set", key=key, value=v, wiz=wiz)
                   for label, v in choices]
        rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
        rows.append([button("↩️ بازگشت", "home")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    def review() -> tuple[str, InlineKeyboardMarkup]:
        config, error = controller.preview()
        lines = ["مرحله ۵ از ۵\n", "✅ <b>مرور و فعالسازی</b>", "",
                 f"🌐 {html.escape(current('ZM_PUBLIC_URL'))}",
                 f"📦 {size_label(number('ZM_MAX_MB', 20))} · "
                 f"⏳ {expiry_label(number('ZM_DEFAULT_EXPIRY_DAYS', 30))} · "
                 f"💾 {quota_text(number('ZM_TENANT_QUOTA_MB', 2048))}"]
        if error:
            lines += ["", f"⚠️ {html.escape(error)}"]
        elif config is not None:
            lines += ["", f"سرور داخلی روی <code>{config.bind_host}:{config.bind_port}</code> اجرا میشود؛ "
                          "آدرس عمومی باید با پروکسی HTTPS به آن برسد."]
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[
            [button("🚀 فعالسازی", "apply")], [button("↩️ بازگشت", "home")]])

    async def show(target: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
        if isinstance(target, CallbackQuery):
            if isinstance(target.message, Message):
                try:
                    await target.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                                   disable_web_page_preview=True)
                    return
                except TelegramBadRequest as exc:
                    if "not modified" in str(exc).lower():
                        return
                await target.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                            disable_web_page_preview=True)
            return
        await target.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)

    async def ack(callback: CallbackQuery, text: str | None = None, alert: bool = False) -> None:
        try:
            await callback.answer(text, show_alert=alert)
        except TelegramBadRequest:
            pass

    def ask_url(wiz: int) -> tuple[str, InlineKeyboardMarkup]:
        prefix = "مرحله ۱ از ۵\n\n" if wiz else ""
        return (prefix + "🌐 <b>آدرس عمومی لینکهای دانلود</b>\n\n"
                "دامنهای را بفرستید که به این سرور اشاره میکند، مثلاً:\n<code>files.example.com</code>\n\n"
                "لینکها به شکل <code>https://دامنه/d/…</code> ساخته میشوند. برای انصراف /cancel.",
                InlineKeyboardMarkup(inline_keyboard=[[button("↩️ انصراف", "home")]]))

    @router.message(Command("files_setup"))
    async def open_home(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show(message, *home_view())

    @router.callback_query(F.data == HOME_CB)
    async def open_home_from_menu(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await ack(callback)
        await show(callback, *home_view())

    @router.message(SetupStates.url, Command("cancel"))
    async def cancel_url(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show(message, *home_view())

    @router.message(SetupStates.url, F.text)
    async def receive_url(message: Message, state: FSMContext) -> None:
        url, reason = normalize_url(message.text or "")
        if url is None:
            await message.answer(f"❌ {reason}\nدوباره بفرستید یا /cancel.", parse_mode=ParseMode.HTML)
            return
        wiz = int((await state.get_data()).get("wiz", 0))
        await state.clear()
        if wiz:
            # Stored now, applied at the last step together with everything else.
            from zikomedia import runtime_config
            stored = runtime_config.load(controller.data_dir)
            stored["ZM_PUBLIC_URL"] = url
            runtime_config.save(controller.data_dir, stored)
            await message.answer(f"✅ آدرس ثبت شد: <code>{html.escape(url)}</code>", parse_mode=ParseMode.HTML)
            await show(message, *picker("size", 1))
            return
        running, error = await controller.update(ZM_PUBLIC_URL=url)
        await message.answer(f"✅ آدرس ذخیره شد: <code>{html.escape(url)}</code>"
                             + (f"\n⚠️ {html.escape(error)}" if error else ""), parse_mode=ParseMode.HTML)
        await show(message, *home_view())

    @router.message(SetupStates.url)
    async def url_not_text(message: Message) -> None:
        await message.answer("لطفاً دامنه را بهصورت متن بفرستید یا /cancel.")

    @router.callback_query(SetupCB.filter())
    async def on_action(callback: CallbackQuery, callback_data: SetupCB, state: FSMContext) -> None:
        action = callback_data.action
        if action == "home":
            await state.clear()
            await ack(callback)
            await show(callback, *home_view())
        elif action in {"wizard", "url"}:
            wiz = int(action == "wizard")
            await state.set_state(SetupStates.url)
            await state.update_data(wiz=wiz)
            await ack(callback)
            await show(callback, *ask_url(wiz))
        elif action == "pick" and callback_data.key in KEYS:
            await ack(callback)
            await show(callback, *picker(callback_data.key, 0))
        elif action == "set" and callback_data.key in KEYS:
            key, value = callback_data.key, callback_data.value
            allowed = {"size": size_choices(), "expiry": EXPIRY_CHOICES, "quota": QUOTA_CHOICES}[key]
            if value not in allowed:
                await ack(callback, "مقدار نامعتبر", alert=True)
                return
            if callback_data.wiz:
                from zikomedia import runtime_config
                stored = runtime_config.load(controller.data_dir)
                stored[KEYS[key]] = str(value)
                runtime_config.save(controller.data_dir, stored)
                await ack(callback, "ثبت شد")
                nxt = WIZARD_NEXT[key]
                await show(callback, *(review() if nxt == "review" else picker(nxt, 1)))
                return
            _running, error = await controller.update(**{KEYS[key]: str(value)})
            await ack(callback, "ذخیره و اعمال شد" if not error else "ذخیره شد؛ خطا را ببینید", alert=bool(error))
            await show(callback, *home_view())
        elif action == "apply":
            await ack(callback, "در حال فعالسازی…")
            running, error = await controller.update(ZM_ENABLED="1")
            if not running:
                await show(callback, f"❌ فعال نشد.\n\n⚠️ {html.escape(error or 'خطای نامشخص')}",
                           InlineKeyboardMarkup(inline_keyboard=[[button("↩️ بازگشت", "home")]]))
                return
            ok, detail = await probe(current("ZM_PUBLIC_URL"))
            text = ("🎉 <b>ZIKO Media فعال شد.</b>\n\n"
                    f"{'✅' if ok else '⚠️'} {html.escape(detail)}\n\n"
                    "حالا یک فایل برای همین ربات بفرستید تا لینک دانلود بگیرید.")
            if not ok:
                text += ("\n\nتا وقتی آدرس عمومی وصل نشود، لینکها ساخته میشوند اما از بیرون باز نمیشوند. "
                         "بعد از تنظیم پروکسی، «🩺 بررسی اتصال» را بزنید.")
            await show(callback, text, InlineKeyboardMarkup(inline_keyboard=[[button("↩️ صفحهی فایلها", "home")]]))
        elif action == "toggle":
            enable = current("ZM_ENABLED", "0") != "1"
            running, error = await controller.update(ZM_ENABLED="1" if enable else "0")
            await ack(callback, ("روشن شد" if running else "روشن نشد؛ خطا را ببینید") if enable else "خاموش شد",
                      alert=enable and not running)
            await show(callback, *home_view())
        elif action == "check":
            await ack(callback, "در حال بررسی…")
            local = "✅ سرور داخلی اجرا میشود." if controller.current() else "⚪️ سرویس خاموش است."
            ok, detail = await probe(current("ZM_PUBLIC_URL"))
            text = f"🩺 <b>بررسی اتصال</b>\n\n{local}\n{'✅' if ok else '❌'} {html.escape(detail)}"
            await show(callback, text, InlineKeyboardMarkup(inline_keyboard=[
                [button("🔁 دوباره", "check")], [button("↩️ بازگشت", "home")]]))
        elif action == "panel":
            service = controller.current()
            if service is None:
                await ack(callback, "سرویس خاموش است.", alert=True)
                return
            await ack(callback)
            url = await service.issue_login_url(user_id=callback.from_user.id, tenant_id=0)
            rows = [[InlineKeyboardButton(text="🖥 باز کردن پنل", url=url)]] if service.config.telegram_url_buttons else []
            rows.append([button("↩️ بازگشت", "home")])
            await show(callback, "🖥 لینک ورود یکبار مصرف (۱۰ دقیقه):\n"
                                 f"<code>{html.escape(url)}</code>\n\nاین لینک را برای کسی نفرستید.",
                       InlineKeyboardMarkup(inline_keyboard=rows))
        else:
            await ack(callback)

    return router
