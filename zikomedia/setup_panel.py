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


def plan_create_help(lang: str) -> str:
    return i18n.t("setup.plan_create.help", lang)


def plan_limits_help(lang: str) -> str:
    return i18n.t("setup.plan_limits.help", lang)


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


def quota_text(mb: int, lang: str = i18n.DEFAULT_LANGUAGE) -> str:
    return i18n.t("master.quota.unlimited", lang) if mb == 0 else f"{mb:,} MB"


def size_label(mb: int, lang: str = i18n.DEFAULT_LANGUAGE) -> str:
    return ("Telegram only (no web link)" if lang == "en" else "فقط تلگرام (بدون لینک وب)") if mb == 0 else f"{mb} MB"


def expiry_label(days: int, lang: str = i18n.DEFAULT_LANGUAGE) -> str:
    if days == 0:
        return "No expiry" if lang == "en" else "بدون انقضا"
    return f"{days} {'days' if lang == 'en' else 'روز'}"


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
        lang = platform_lang()
        running = controller.current() is not None
        enabled = current("ZM_ENABLED", "0") == "1"
        url = current("ZM_PUBLIC_URL")
        if running:
            state = i18n.t("setup.home.state_on", lang)
        elif enabled and controller.last_error:
            state = i18n.t("setup.home.state_error", lang)
        else:
            state = i18n.t("setup.home.state_off", lang)
        lines = [
            i18n.t("setup.home.title", lang), "",
            i18n.t("setup.home.status_line", lang, state=state),
            i18n.t("setup.home.url_line", lang,
                   url=f"<code>{html.escape(url)}</code>" if url else i18n.t("setup.home.url_unset", lang)),
            i18n.t("setup.home.size_line", lang, size=size_label(number("ZM_MAX_MB", 20), lang))
            + ("" if number("ZM_MAX_MB", 20) == 0 else i18n.t("setup.home.size_bigger_suffix", lang)),
            i18n.t("setup.home.expiry_line", lang, expiry=expiry_label(number("ZM_DEFAULT_EXPIRY_DAYS", 30), lang)),
            i18n.t("setup.home.quota_line", lang, quota=quota_text(number("ZM_TENANT_QUOTA_MB", 2048), lang)),
            i18n.t("setup.home.card_line", lang,
                   card=("<code>" + html.escape(current("ZM_CARD_NUMBER")) + "</code>") if current("ZM_CARD_NUMBER")
                   else i18n.t("setup.home.card_unset", lang)),
        ]
        if controller.last_error:
            lines += ["", f"⚠️ {html.escape(controller.last_error)}"]
        if not url:
            lines += ["", i18n.t("setup.home.start_wizard_hint", lang)]
        rows = [[button(i18n.t("setup.btn_wizard", lang), "wizard")]]
        if url:
            rows.append([button(i18n.t("setup.btn_disable", lang) if enabled
                                else i18n.t("setup.btn_enable", lang), "toggle")])
        rows += [
            [button(i18n.t("setup.btn_url", lang), "url"), button(i18n.t("setup.btn_size", lang), "pick", key="size")],
            [button(i18n.t("setup.btn_expiry", lang), "pick", key="expiry"),
             button(i18n.t("setup.btn_quota", lang), "pick", key="quota")],
            [button(i18n.t("setup.btn_card", lang), "card")],
        ]
        if url:
            rows.append([button(i18n.t("setup.btn_check", lang), "check")])
        if running:
            rows.append([button(i18n.t("setup.btn_web_panel", lang), "panel")])
        if running:
            rows.append([button(i18n.t("setup.btn_plans", lang), "plans"),
                        button(i18n.t("setup.btn_receipts", lang), "receipts")])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    def picker(key: str, wiz: int) -> tuple[str, InlineKeyboardMarkup]:
        lang = platform_lang()
        step = {"size": "2", "expiry": "3", "quota": "4"}[key]
        prefix = i18n.t("setup.wizard_step", lang, step=step) if wiz else ""
        if key == "size":
            text = prefix + i18n.t("setup.picker.size.title", lang)
            choices = [(size_label(v, lang), v) for v in size_choices()]
        elif key == "expiry":
            text = prefix + i18n.t("setup.picker.expiry.title", lang)
            choices = [(expiry_label(v, lang), v) for v in EXPIRY_CHOICES]
        else:
            text = prefix + i18n.t("setup.picker.quota.title", lang)
            unlimited = i18n.t("master.quota.unlimited", lang)
            choices = [(unlimited if v == 0 else f"{v // 1024} GB" if v >= 1024 else f"{v} MB", v)
                       for v in QUOTA_CHOICES]
        current_value = number(KEYS[key], -1)
        buttons = [button(("✅ " if v == current_value else "") + label, "set", key=key, value=v, wiz=wiz)
                   for label, v in choices]
        rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
        rows.append([button(i18n.t("setup.btn_back", lang), "home")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    def review() -> tuple[str, InlineKeyboardMarkup]:
        lang = platform_lang()
        config, error = controller.preview()
        lines = [i18n.t("setup.wizard_step", lang, step="5").rstrip("\n"), i18n.t("setup.review.title", lang), "",
                 f"🌐 {html.escape(current('ZM_PUBLIC_URL'))}",
                 f"📦 {size_label(number('ZM_MAX_MB', 20), lang)} · "
                 f"⏳ {expiry_label(number('ZM_DEFAULT_EXPIRY_DAYS', 30), lang)} · "
                 f"💾 {quota_text(number('ZM_TENANT_QUOTA_MB', 2048), lang)}"]
        if error:
            lines += ["", f"⚠️ {html.escape(error)}"]
        elif config is not None:
            lines += ["", i18n.t("setup.review.server_line", lang, host=config.bind_host, port=config.bind_port)]
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[
            [button(i18n.t("setup.btn_apply", lang), "apply")], [button(i18n.t("setup.btn_back", lang), "home")]])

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
        lang = platform_lang()
        prefix = i18n.t("setup.wizard_step", lang, step="1") if wiz else ""
        return (prefix + i18n.t("setup.ask_url.title", lang),
                InlineKeyboardMarkup(inline_keyboard=[[button(i18n.t("setup.btn_cancel", lang), "home")]]))

    def ask_card() -> tuple[str, InlineKeyboardMarkup]:
        lang = platform_lang()
        return (i18n.t("setup.ask_card.title", lang),
                InlineKeyboardMarkup(inline_keyboard=[[button(i18n.t("setup.btn_cancel", lang), "home")]]))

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
                       name=html.escape(p.name), price=p.price_toman, quota=quota_text(p.quota_mb, lang),
                       duration=duration)
                + (i18n.t("setup.plans.limits_suffix", lang, file_cap=quota_text(p.max_file_mb, lang),
                          user_cap=quota_text(p.per_user_quota_mb, lang))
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
        lang = platform_lang()
        url, reason = normalize_url(message.text or "")
        if url is None:
            await message.answer(i18n.t("setup.msg.invalid_url", lang, reason=reason), parse_mode=ParseMode.HTML)
            return
        wiz = int((await state.get_data()).get("wiz", 0))
        await state.clear()
        if wiz:
            # Stored now, applied at the last step together with everything else.
            from zikomedia import runtime_config
            stored = runtime_config.load(controller.data_dir)
            stored["ZM_PUBLIC_URL"] = url
            runtime_config.save(controller.data_dir, stored)
            await message.answer(i18n.t("setup.msg.url_saved_wizard", lang, url=f"<code>{html.escape(url)}</code>"),
                                 parse_mode=ParseMode.HTML)
            await show(message, *picker("size", 1))
            return
        running, error = await controller.update(ZM_PUBLIC_URL=url)
        await message.answer(i18n.t("setup.msg.url_saved", lang, url=f"<code>{html.escape(url)}</code>")
                             + (f"\n⚠️ {html.escape(error)}" if error else ""), parse_mode=ParseMode.HTML)
        await show(message, *home_view())

    @router.message(SetupStates.url)
    async def url_not_text(message: Message) -> None:
        await message.answer(i18n.t("setup.msg.url_not_text", platform_lang()))

    @router.message(SetupStates.card, Command("cancel"))
    async def cancel_card(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show(message, *home_view())

    @router.message(SetupStates.card, F.text)
    async def receive_card(message: Message, state: FSMContext) -> None:
        lang = platform_lang()
        await state.clear()
        raw = (message.text or "").strip()
        if raw == "-":
            running, error = await controller.update(ZM_CARD_NUMBER="", ZM_CARD_HOLDER="")
            await message.answer(i18n.t("setup.msg.card_cleared", lang)
                                 + (f"\n⚠️ {html.escape(error)}" if error else ""))
            await show(message, *home_view())
            return
        number_part, _, holder_part = raw.partition("|")
        card_number = number_part.strip()
        card_holder = holder_part.strip()
        _running, error = await controller.update(ZM_CARD_NUMBER=card_number, ZM_CARD_HOLDER=card_holder)
        await message.answer((i18n.t("setup.msg.card_saved", lang) if not error else f"⚠️ {html.escape(error)}"),
                             parse_mode=ParseMode.HTML)
        await show(message, *home_view())

    @router.message(SetupStates.card)
    async def card_not_text(message: Message) -> None:
        await message.answer(i18n.t("setup.msg.not_text", platform_lang()))

    @router.message(SetupStates.plan_new, Command("cancel"))
    async def cancel_plan_new(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show(message, *(await plans_view()))

    @router.message(SetupStates.plan_new, F.text)
    async def receive_plan_new(message: Message, state: FSMContext) -> None:
        lang = platform_lang()
        parts = [p.strip() for p in (message.text or "").split("|")]
        if len(parts) != 4:
            await message.answer(i18n.t("setup.plan_new.format_error", lang), parse_mode=ParseMode.HTML)
            return
        name, price_raw, quota_raw, duration_raw = parts
        if not (is_uint(price_raw) and is_uint(quota_raw) and is_uint(duration_raw)):
            await message.answer(i18n.t("setup.plan_new.value_error", lang))
            return
        service = controller.current()
        if service is None:
            await state.clear()
            await message.answer(i18n.t("setup.msg.service_off_short", lang))
            return
        try:
            await service.store.create_plan(
                name=name, quota_mb=int(quota_raw), price_toman=int(price_raw),
                duration_days=int(duration_raw), actor=f"admin:{message.from_user.id if message.from_user else 0}")
        except ValueError as exc:
            await message.answer(f"❌ {html.escape(str(exc))}\nدوباره بفرستید یا /cancel.")
            return
        await state.clear()
        await message.answer(i18n.t("setup.create_plan.saved", lang))
        await show(message, *(await plans_view()))

    @router.message(SetupStates.plan_new)
    async def plan_new_not_text(message: Message) -> None:
        await message.answer(i18n.t("setup.msg.not_text", platform_lang()))

    @router.message(SetupStates.plan_limits, Command("cancel"))
    async def cancel_plan_limits(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show(message, *(await plans_view()))

    @router.message(SetupStates.plan_limits, F.text)
    async def receive_plan_limits(message: Message, state: FSMContext) -> None:
        lang = platform_lang()
        data = await state.get_data()
        plan_id = int(data.get("plan_id", 0))
        parts = [p.strip() for p in (message.text or "").split("|")]
        if len(parts) != 2 or not all(is_uint(p) for p in parts):
            await message.answer(i18n.t("setup.plan_limits.format_error", lang), parse_mode=ParseMode.HTML)
            return
        service = controller.current()
        if service is None:
            await state.clear()
            await message.answer(i18n.t("setup.msg.service_off_short", lang))
            return
        result = await service.store.set_plan_limits(
            plan_id, max_file_mb=int(parts[0]), per_user_quota_mb=int(parts[1]),
            actor=f"admin:{message.from_user.id if message.from_user else 0}")
        await state.clear()
        if result is None:
            await message.answer(i18n.t("setup.plan_limits.not_found", lang))
        else:
            await message.answer(i18n.t("setup.plan_limits.saved", lang))
        await show(message, *(await plans_view()))

    @router.message(SetupStates.plan_limits)
    async def plan_limits_not_text(message: Message) -> None:
        await message.answer(i18n.t("setup.msg.not_text", platform_lang()))

    @router.callback_query(SetupCB.filter())
    async def on_action(callback: CallbackQuery, callback_data: SetupCB, state: FSMContext) -> None:
        lang = platform_lang()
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
                await ack(callback, i18n.t("setup.msg.invalid_value", lang), alert=True)
                return
            if callback_data.wiz:
                from zikomedia import runtime_config
                stored = runtime_config.load(controller.data_dir)
                stored[KEYS[key]] = str(value)
                runtime_config.save(controller.data_dir, stored)
                await ack(callback, i18n.t("setup.msg.value_stored", lang))
                nxt = WIZARD_NEXT[key]
                await show(callback, *(review() if nxt == "review" else picker(nxt, 1)))
                return
            _running, error = await controller.update(**{KEYS[key]: str(value)})
            await ack(callback, i18n.t("setup.msg.value_saved_applied", lang) if not error
                      else i18n.t("setup.msg.value_saved_error", lang), alert=bool(error))
            await show(callback, *home_view())
        elif action == "apply":
            await ack(callback, i18n.t("setup.msg.applying", lang))
            running, error = await controller.update(ZM_ENABLED="1")
            if not running:
                await show(callback, i18n.t("setup.msg.not_applied", lang,
                                            error=html.escape(error or i18n.t("setup.msg.unknown_error", lang))),
                           InlineKeyboardMarkup(inline_keyboard=[[button(i18n.t("setup.btn_back", lang), "home")]]))
                return
            ok, detail = await probe(current("ZM_PUBLIC_URL"))
            text = (i18n.t("setup.msg.applied_title", lang) + "\n\n"
                    f"{'✅' if ok else '⚠️'} {html.escape(detail)}\n\n"
                    + i18n.t("setup.msg.applied_followup", lang))
            if not ok:
                text += i18n.t("setup.msg.applied_domain_pending", lang)
            await show(callback, text, InlineKeyboardMarkup(inline_keyboard=[
                [button(i18n.t("setup.btn_back_to_files", lang), "home")]]))
        elif action == "toggle":
            enable = current("ZM_ENABLED", "0") != "1"
            running, error = await controller.update(ZM_ENABLED="1" if enable else "0")
            await ack(callback, (i18n.t("setup.msg.toggled_on", lang) if running
                                 else i18n.t("setup.msg.toggled_on_failed", lang)) if enable
                      else i18n.t("setup.msg.toggled_off", lang),
                      alert=enable and not running)
            await show(callback, *home_view())
        elif action == "check":
            await ack(callback, i18n.t("setup.msg.checking", lang))
            local = i18n.t("setup.check.local_on", lang) if controller.current() else i18n.t("setup.check.local_off", lang)
            ok, detail = await probe(current("ZM_PUBLIC_URL"))
            text = f"{i18n.t('setup.check.title', lang)}\n\n{local}\n{'✅' if ok else '❌'} {html.escape(detail)}"
            await show(callback, text, InlineKeyboardMarkup(inline_keyboard=[
                [button(i18n.t("setup.btn_retry", lang), "check")], [button(i18n.t("setup.btn_back", lang), "home")]]))
        elif action == "panel":
            service = controller.current()
            if service is None:
                await ack(callback, i18n.t("setup.msg.service_off_short", lang), alert=True)
                return
            await ack(callback)
            url = await service.issue_login_url(user_id=callback.from_user.id, tenant_id=0)
            rows = ([[InlineKeyboardButton(text=i18n.t("setup.btn_web_panel", lang), url=url)]]
                    if service.config.telegram_url_buttons else [])
            rows.append([button(i18n.t("setup.btn_back", lang), "home")])
            await show(callback, i18n.t("setup.panel_link.title", lang, url=f"<code>{html.escape(url)}</code>"),
                       InlineKeyboardMarkup(inline_keyboard=rows))
        elif action == "card":
            await state.set_state(SetupStates.card)
            await ack(callback)
            await show(callback, *ask_card())
        elif action == "plans":
            if controller.current() is None:
                await ack(callback, i18n.t("setup.msg.service_off_alert", lang), alert=True)
                return
            await ack(callback)
            await show(callback, *(await plans_view()))
        elif action == "plan_new":
            if controller.current() is None:
                await ack(callback, i18n.t("setup.msg.service_off_alert", lang), alert=True)
                return
            await state.set_state(SetupStates.plan_new)
            await ack(callback)
            await show(callback, plan_create_help(lang), InlineKeyboardMarkup(inline_keyboard=[
                [button(i18n.t("setup.btn_cancel", lang), "plans")]]))
        elif action == "plan_toggle":
            service = controller.current()
            if service is None:
                await ack(callback, i18n.t("setup.msg.service_off_short", lang), alert=True)
                return
            plan = await service.store.get_plan(callback_data.value)
            if plan is None:
                await ack(callback, i18n.t("setup.msg.plan_not_found", lang), alert=True)
                return
            await service.store.set_plan_active(plan.id, not plan.active,
                                                actor=f"admin:{callback.from_user.id}")
            await ack(callback, i18n.t("setup.msg.plan_toggled", lang))
            await show(callback, *(await plans_view()))
        elif action == "plan_limits":
            service = controller.current()
            if service is None:
                await ack(callback, i18n.t("setup.msg.service_off_short", lang), alert=True)
                return
            plan = await service.store.get_plan(callback_data.value)
            if plan is None:
                await ack(callback, i18n.t("setup.msg.plan_not_found", lang), alert=True)
                return
            await state.set_state(SetupStates.plan_limits)
            await state.update_data(plan_id=plan.id)
            await ack(callback)
            await show(callback, plan_limits_help(lang), InlineKeyboardMarkup(inline_keyboard=[
                [button(i18n.t("setup.btn_cancel", lang), "plans")]]))
        elif action == "receipts":
            if controller.current() is None:
                await ack(callback, i18n.t("setup.msg.service_off_alert", lang), alert=True)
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
                                                                     photo_sha256=receipt.photo_sha256,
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
