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
from zikomedia import i18n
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
    action: str  # home | wizard | toggle | url | pick | set | check | panel | apply | plans |
                 # plan_new | plan_toggle | plan_limits | receipts | receipt | receipt_approve |
                 # receipt_reject | card
    key: str = ""
    value: int = 0
    wiz: int = 0


class SetupStates(StatesGroup):
    url = State()
    plan_new = State()
    card = State()
    plan_limits = State()


PLAN_CREATE_HELP = (
    "➕ <b>پلن جدید</b>\n\n"
    "یک پیام با این فرمت بفرستید (هر مقدار با <code>|</code> جدا شود):\n"
    "<code>نام پلن | قیمت به تومان | سهمیه به MB | مدت به روز</code>\n\n"
    "مثال:\n<code>پلن طلایی | 150000 | 20480 | 30</code>\n\n"
    "سهمیه ۰ = نامحدود، مدت ۰ = بدون انقضا (پلن تا غیرفعال شدن توسط مدیر باقی میماند).\n"
    "برای انصراف /cancel."
)

PLAN_LIMITS_HELP = (
    "📏 <b>سقف اختیاری این پلن</b>\n\n"
    "علاوه بر سهمیه کل، میتوانید سقف هر فایل و سقف هر کاربر (در رباتهای «همهی کاربران») را هم "
    "برای این پلن تعیین کنید. این سقفها، در کنار تنظیمات خودِ ربات، به صورت سختگیرانهتر اعمال "
    "میشوند (نه جایگزین آن).\n\n"
    "دو عدد با <code>|</code> جدا بفرستید (MB؛ ۰ = این پلن سقفی اضافه نمیکند):\n"
    "<code>سقف هر فایل | سقف هر کاربر</code>\n\nمثال: <code>500 | 0</code>\nبرای انصراف /cancel."
)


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
            f"💳 کارت پرداخت: {('<code>' + html.escape(current('ZM_CARD_NUMBER')) + '</code>') if current('ZM_CARD_NUMBER') else '— تنظیم نشده'}",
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
            [button("💳 کارت پرداخت", "card")],
        ]
        if url:
            rows.append([button("🩺 بررسی اتصال", "check")])
        if running:
            rows.append([button("🖥 ورود به پنل وب", "panel")])
        if running:
            rows.append([button("📦 پلنها", "plans"), button("🧾 رسیدهای در انتظار", "receipts")])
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

    def ask_card() -> tuple[str, InlineKeyboardMarkup]:
        return ("💳 <b>کارت پرداخت (برای رسید کارتبهکارت)</b>\n\n"
                "شماره کارت و (اختیاری) نام صاحب کارت را با <code>|</code> جدا کنید:\n"
                "<code>6037-9977-1234-5678 | علی رضایی</code>\n\n"
                "برای حذف و خاموش کردن مسیر پرداخت، فقط یک خط تیره <code>-</code> بفرستید.\n"
                "برای انصراف /cancel.",
                InlineKeyboardMarkup(inline_keyboard=[[button("↩️ انصراف", "home")]]))

    # ------------------------------------------------------------------ plans & receipts (admin)
    def platform_lang() -> str:
        """The platform admin's chosen language for the plan/receipt review screens -- the same
        platform-wide switch as master.py's own pre-connect screens (this panel is reached only
        by a platform admin, never by a bot owner, so it is not tied to any one tenant's
        per-bot language)."""
        return i18n.load_platform_language(controller.data_dir)

    async def plans_view() -> tuple[str, InlineKeyboardMarkup]:
        lang = platform_lang()
        service = controller.current()
        plans = await service.store.list_plans()
        lines = [i18n.t("setup.plans.title", lang), ""]
        rows: list[list[InlineKeyboardButton]] = []
        if not plans:
            lines.append(i18n.t("setup.plans.empty", lang))
        for p in plans:
            duration = (i18n.t("setup.plans.duration_unlimited", lang) if p.duration_days == 0
                        else f"{p.duration_days} {'days' if lang == 'en' else 'روز'}")
            lines.append(
                i18n.t("setup.plans.row", lang, active_icon="✅" if p.active else "🚫",
                       name=html.escape(p.name), price=p.price_toman, quota=quota_text(p.quota_mb),
                       duration=duration)
                + (i18n.t("setup.plans.limits_suffix", lang, file_cap=quota_text(p.max_file_mb),
                          user_cap=quota_text(p.per_user_quota_mb))
                   if p.max_file_mb or p.per_user_quota_mb else ""))
            rows.append([
                button((i18n.t("setup.plans.btn_deactivate", lang) if p.active
                        else i18n.t("setup.plans.btn_activate", lang)), "plan_toggle", value=p.id),
                button(i18n.t("setup.plans.btn_limits", lang), "plan_limits", value=p.id),
            ])
        rows.append([button(i18n.t("setup.plans.btn_new", lang), "plan_new")])
        rows.append([button("↩️ بازگشت", "home")])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    async def receipts_view() -> tuple[str, InlineKeyboardMarkup]:
        lang = platform_lang()
        service = controller.current()
        receipts = await service.store.list_pending_receipts()
        if not receipts:
            return i18n.t("setup.receipts.empty", lang), InlineKeyboardMarkup(
                inline_keyboard=[[button("↩️ بازگشت", "home")]])
        lines = [i18n.t("setup.receipts.title", lang, count=len(receipts)), "",
                 i18n.t("setup.receipts.pick_hint", lang)]
        rows = [[button(i18n.t("setup.receipts.row", lang, id=r.id, amount=r.amount_toman,
                               date=r.submitted_at[:10]), "receipt", value=r.id)]
                for r in receipts]
        rows.append([button("↩️ بازگشت", "home")])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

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

    @router.message(SetupStates.card, Command("cancel"))
    async def cancel_card(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show(message, *home_view())

    @router.message(SetupStates.card, F.text)
    async def receive_card(message: Message, state: FSMContext) -> None:
        await state.clear()
        raw = (message.text or "").strip()
        if raw == "-":
            running, error = await controller.update(ZM_CARD_NUMBER="", ZM_CARD_HOLDER="")
            await message.answer("✅ مسیر پرداخت کارتبهکارت خاموش شد."
                                 + (f"\n⚠️ {html.escape(error)}" if error else ""))
            await show(message, *home_view())
            return
        number_part, _, holder_part = raw.partition("|")
        card_number = number_part.strip()
        card_holder = holder_part.strip()
        _running, error = await controller.update(ZM_CARD_NUMBER=card_number, ZM_CARD_HOLDER=card_holder)
        await message.answer(("✅ کارت پرداخت ذخیره شد." if not error else f"⚠️ {html.escape(error)}"),
                             parse_mode=ParseMode.HTML)
        await show(message, *home_view())

    @router.message(SetupStates.card)
    async def card_not_text(message: Message) -> None:
        await message.answer("لطفاً بهصورت متن بفرستید یا /cancel.")

    @router.message(SetupStates.plan_new, Command("cancel"))
    async def cancel_plan_new(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show(message, *(await plans_view()))

    @router.message(SetupStates.plan_new, F.text)
    async def receive_plan_new(message: Message, state: FSMContext) -> None:
        parts = [p.strip() for p in (message.text or "").split("|")]
        if len(parts) != 4:
            await message.answer("❌ فرمت اشتباه است. دقیقاً ۴ مقدار با <code>|</code> جدا کنید یا /cancel.",
                                 parse_mode=ParseMode.HTML)
            return
        name, price_raw, quota_raw, duration_raw = parts
        if not (is_uint(price_raw) and is_uint(quota_raw) and is_uint(duration_raw)):
            await message.answer("❌ قیمت، سهمیه و مدت باید عدد صحیح و نامنفی باشند. دوباره بفرستید یا /cancel.")
            return
        service = controller.current()
        if service is None:
            await state.clear()
            await message.answer("❌ سرویس فایل خاموش شده است.")
            return
        try:
            await service.store.create_plan(
                name=name, quota_mb=int(quota_raw), price_toman=int(price_raw),
                duration_days=int(duration_raw), actor=f"admin:{message.from_user.id if message.from_user else 0}")
        except ValueError as exc:
            await message.answer(f"❌ {html.escape(str(exc))}\nدوباره بفرستید یا /cancel.")
            return
        await state.clear()
        await message.answer(i18n.t("setup.create_plan.saved", platform_lang()))
        await show(message, *(await plans_view()))

    @router.message(SetupStates.plan_new)
    async def plan_new_not_text(message: Message) -> None:
        await message.answer("لطفاً بهصورت متن بفرستید یا /cancel.")

    @router.message(SetupStates.plan_limits, Command("cancel"))
    async def cancel_plan_limits(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show(message, *(await plans_view()))

    @router.message(SetupStates.plan_limits, F.text)
    async def receive_plan_limits(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        plan_id = int(data.get("plan_id", 0))
        parts = [p.strip() for p in (message.text or "").split("|")]
        if len(parts) != 2 or not all(is_uint(p) for p in parts):
            await message.answer("❌ دو عدد صحیح و نامنفی با <code>|</code> جدا بفرستید یا /cancel.",
                                 parse_mode=ParseMode.HTML)
            return
        service = controller.current()
        if service is None:
            await state.clear()
            await message.answer("❌ سرویس فایل خاموش شده است.")
            return
        result = await service.store.set_plan_limits(
            plan_id, max_file_mb=int(parts[0]), per_user_quota_mb=int(parts[1]),
            actor=f"admin:{message.from_user.id if message.from_user else 0}")
        await state.clear()
        if result is None:
            await message.answer(i18n.t("setup.plan_limits.not_found", platform_lang()))
        else:
            await message.answer(i18n.t("setup.plan_limits.saved", platform_lang()))
        await show(message, *(await plans_view()))

    @router.message(SetupStates.plan_limits)
    async def plan_limits_not_text(message: Message) -> None:
        await message.answer("لطفاً بهصورت متن بفرستید یا /cancel.")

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
        elif action == "card":
            await state.set_state(SetupStates.card)
            await ack(callback)
            await show(callback, *ask_card())
        elif action == "plans":
            if controller.current() is None:
                await ack(callback, "اول سرویس فایل را روشن کنید.", alert=True)
                return
            await ack(callback)
            await show(callback, *(await plans_view()))
        elif action == "plan_new":
            if controller.current() is None:
                await ack(callback, "اول سرویس فایل را روشن کنید.", alert=True)
                return
            await state.set_state(SetupStates.plan_new)
            await ack(callback)
            await show(callback, PLAN_CREATE_HELP, InlineKeyboardMarkup(inline_keyboard=[
                [button("↩️ انصراف", "plans")]]))
        elif action == "plan_toggle":
            service = controller.current()
            if service is None:
                await ack(callback, "سرویس خاموش است.", alert=True)
                return
            plan = await service.store.get_plan(callback_data.value)
            if plan is None:
                await ack(callback, "پلن پیدا نشد.", alert=True)
                return
            await service.store.set_plan_active(plan.id, not plan.active,
                                                actor=f"admin:{callback.from_user.id}")
            await ack(callback, "بهروز شد")
            await show(callback, *(await plans_view()))
        elif action == "plan_limits":
            service = controller.current()
            if service is None:
                await ack(callback, "سرویس خاموش است.", alert=True)
                return
            plan = await service.store.get_plan(callback_data.value)
            if plan is None:
                await ack(callback, "پلن پیدا نشد.", alert=True)
                return
            await state.set_state(SetupStates.plan_limits)
            await state.update_data(plan_id=plan.id)
            await ack(callback)
            await show(callback, PLAN_LIMITS_HELP, InlineKeyboardMarkup(inline_keyboard=[
                [button("↩️ انصراف", "plans")]]))
        elif action == "receipts":
            if controller.current() is None:
                await ack(callback, "اول سرویس فایل را روشن کنید.", alert=True)
                return
            await ack(callback)
            await show(callback, *(await receipts_view()))
        elif action == "receipt":
            service = controller.current()
            if service is None:
                await ack(callback, "سرویس خاموش است.", alert=True)
                return
            receipt = await service.store.get_receipt(callback_data.value)
            if receipt is None or receipt.status != "pending":
                await ack(callback, "این رسید دیگر در انتظار نیست.", alert=True)
                await show(callback, *(await receipts_view()))
                return
            plan = await service.store.get_plan(receipt.plan_id)
            await ack(callback)
            duplicates = await service.store.find_receipts_by_photo(receipt.photo_unique_id,
                                                                     exclude_id=receipt.id)
            dup_line = ""
            if duplicates:
                statuses = "، ".join(f"#{d.id} ({d.status})" for d in duplicates[:5])
                dup_line = (f"\n\n⚠️ <b>همین عکس رسید قبلاً هم ارسال شده بود:</b> {statuses}\n"
                           "قبل از تأیید بررسی شود -- این عکس ممکن است بیش از یک بار استفاده شود.")
            caption = (f"🧾 رسید #{receipt.id}\n"
                      f"👤 شناسه کاربر: <code>{receipt.requested_by}</code>\n"
                      f"📦 پلن: {html.escape(plan.name) if plan else '؟'}\n"
                      f"💰 مبلغ: {receipt.amount_toman:,} تومان\n"
                      f"🗓 {receipt.submitted_at[:10]}" + dup_line)
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [button("✅ تأیید", "receipt_approve", value=receipt.id),
                 button("❌ رد", "receipt_reject", value=receipt.id)]])
            try:
                await callback.bot.send_photo(chat_id=callback.message.chat.id, photo=receipt.photo_file_id,
                                              caption=caption, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramBadRequest:
                await show(callback, caption + "\n\n⚠️ نمایش عکس رسید ممکن نشد.", kb)
        elif action in {"receipt_approve", "receipt_reject"}:
            service = controller.current()
            if service is None:
                await ack(callback, "سرویس خاموش است.", alert=True)
                return
            approved = action == "receipt_approve"
            receipt_before = await service.store.get_receipt(callback_data.value)
            result = await service.store.review_receipt(
                callback_data.value, approved=approved, reviewed_by=callback.from_user.id)
            if result is None:
                await ack(callback, "قبلاً بررسی شده یا پیدا نشد.", alert=True)
                return
            await ack(callback, "تأیید شد ✅" if approved else "رد شد ❌")
            try:
                if isinstance(callback.message, Message):
                    await callback.message.edit_caption(
                        caption=(callback.message.caption or "") + ("\n\n✅ تأیید شد" if approved else "\n\n❌ رد شد"),
                        parse_mode=ParseMode.HTML)
            except TelegramBadRequest:
                pass
            if receipt_before is not None:
                try:
                    await callback.bot.send_message(
                        chat_id=receipt_before.requested_by,
                        text=("✅ رسید پرداخت شما تأیید شد؛ پلن فعال شد." if approved
                             else "❌ رسید پرداخت شما رد شد. برای پیگیری با مدیر در ارتباط باشید."))
                except Exception:
                    logger.info("Receipt review notification failed requested_by=%s",
                               receipt_before.requested_by, exc_info=True)
        else:
            await ack(callback)

    return router
