"""User-facing text catalog for ZIKO Media's Telegram bots.

Phase 1 of i18n: covers the fully-static, user-facing strings that are safe to extract without
risking a mismatched placeholder in a one-pass rewrite I cannot execute-test here --
``zikomedia.bot``'s ``ERRORS`` and a handful of its other short messages, and
``zikomedia.delivery``'s ``STATE_TEXT`` and join/panel strings. Everything else in the product
(``master.py``, ``setup_panel.py`` -- both admin-facing, presumably the operator's own language --
and the larger dynamic templates in ``web.py``/``bot.py``/``delivery.py`` that interpolate a file
name, a brand name or other admin-chosen text) is NOT covered yet and stays Persian-only; see
docs/ARCHITECTURE.md or the latest patch notes for what remains.

``fa`` is authoritative and default: every key here was copied verbatim from the strings that
existed before this module did, so a tenant whose language is unset (or whose language column
reads 'fa', the migration's own default) sees EXACTLY the same text as before i18n existed.
"""
from __future__ import annotations

SUPPORTED_LANGUAGES = ("fa", "en")
DEFAULT_LANGUAGE = "fa"

_CATALOG: dict[str, dict[str, str]] = {
    "fa": {
        # zikomedia.bot: ERRORS
        "error.too_large": "❌ حجم فایل بیشتر از حد مجاز است (حداکثر {limit_mb} مگابایت).",
        "error.quota": "❌ فضای ذخیره‌سازی این ربات پر شده است (سقف {quota_mb} مگابایت). چند فایل قدیمی را حذف کنید.",
        "error.suspended": "⛔️ سرویس فایل این ربات موقتاً غیرفعال است.",
        "error.telegram": "⚠️ دریافت فایل از تلگرام انجام نشد. چند لحظه بعد دوباره بفرستید.",
        "error.storage": "⚠️ ذخیره‌ی فایل انجام نشد. لطفاً دوباره تلاش کنید.",
        "error.empty": "❌ فایل خالی است.",
        "error.unsupported": "❌ این نوع پیام پشتیبانی نمی‌شود. سند، ویدیو، صدا، عکس، استیکر یا GIF بفرستید.",
        "error.banned": "⛔️ دسترسی شما به سرویس فایل این ربات مسدود شده است.",
        "error.rate": "⏳ تعداد ارسال‌ها زیاد است. یک دقیقه صبر کنید.",
        # zikomedia.bot: short standalone messages
        "bot.service_off": "⏸ سرویس فایل موقتاً خاموش است. کمی بعد دوباره امتحان کنید.",
        "bot.cancelled": "✖️ لغو شد.",
        "bot.password_too_many_tries": "⏳ تلاش‌ها زیاد بود. ۱۰ دقیقه بعد دوباره امتحان کنید.",
        "bot.password_wrong": "❌ رمز نادرست است. دوباره بفرستید یا /cancel.",
        "bot.receiving": "⏳ در حال دریافت و ذخیره‌ی فایل…",
        "bot.no_files_yet": "📭 هنوز فایلی ذخیره نشده است. یک فایل بفرستید تا لینک بگیرید.",
        "bot.panel_link_intro": "🖥 لینک ورود به پنل مدیریت فایل‌ها (یک‌بار مصرف، ۱۰ دقیقه اعتبار):",
        "bot.panel_link_warning": "این لینک را برای کسی نفرستید.",
        # zikomedia.delivery: STATE_TEXT
        "state.not_found": "❌ این لینک پیدا نشد.",
        "state.revoked": "⛔️ این لینک باطل شده است.",
        "state.deleted": "🗑 این فایل حذف شده است.",
        "state.expired": "⌛️ مهلت این لینک تمام شده است.",
        "state.exhausted": "🚫 سقف دانلود این لینک پر شده است.",
        "state.suspended": "⏸ این سرویس موقتاً غیرفعال است.",
        "state.banned": "⛔️ دسترسی شما به این ربات مسدود شده است.",
        "delivery.join_button": "📢 عضویت در {title}",
        "delivery.joined_button": "✅ عضو شدم",
        # zikomedia.master: pre-connect screens shown before a specific bot is picked
        # (platform-wide language, set by a platform admin; see i18n.load_platform_language)
        "master.welcome": "به <b>ZIKO Media</b> خوش آمدید 👋\n\nاینجا می‌توانید در چند دقیقه ربات آپلود اختصاصی خودتان را بسازید 👇\n\n➕ <b>ساخت ربات جدید</b> — ساخت ربات در ۳ قدم\n🤖 <b>ربات‌های من</b> — مدیریت و آمار ربات‌های قبلی\n📖 <b>راهنما</b> — آموزش قدم‌به‌قدم\n\n⚠️ <b>قبل از ساخت ربات، قوانین را بخوانید:</b>\n• مسئولیت فایل‌ها و محتوای ربات با خودتان است.\n• از توکن ربات‌تان محافظت کنید و آن را به کسی ندهید.",
        "master.connect_help": "➕ <b>ساخت ربات جدید — ۳ قدم ساده:</b>\n\n1️⃣ به <b>@BotFather</b> بروید و با دستور <code>/newbot</code> یک ربات بسازید.\n2️⃣ توکنی را که BotFather می‌دهد <b>کپی</b> کنید.\n3️⃣ توکن را <b>همین‌جا بفرستید</b> — بررسی و ثبتش می‌کنم ✅\n\n💡 اگر ربات قبلی دارید و توکن جدید گرفته‌اید، با ارسال توکن جدید همان ربات به‌روز می‌شود.\n🔒 پیام توکن بلافاصله حذف و توکن رمزنگاری‌شده ذخیره می‌شود. انصراف: /cancel",
        "master.help": "📖 <b>راهنما</b>\n\n<b>ساخت ربات</b>\n۱. «➕ ساخت ربات جدید» را بزنید.\n۲. در @BotFather با <code>/newbot</code> ربات بسازید و توکن را کپی کنید.\n۳. توکن را اینجا بفرستید.\n\n<b>استفاده</b>\nربات خودتان را باز کنید و /start بزنید. با دکمه‌های پایین صفحه:\n⬆️ آپلود فایل · 📂 آپلود گروهی · 📊 آمار · 📢 پیام همگانی · ⚙️ تنظیمات · 🚫 خاموش/روشن\n\nهر فایلی بفرستید، یک لینک دانلود امن می‌گیرید. رمز، انقضا و سقف دانلود لینک‌ها از پنل وب (/panel) تنظیم می‌شود.",
        "master.btn_connect": "➕ ساخت ربات جدید",
        "master.btn_mine": "🤖 ربات‌های من",
        "master.btn_help": "📖 راهنما",
        "master.btn_menu": "↩️ منو",
        "master.btn_admin_files": "📁 تنظیمات فایل و لینک (مدیر)",
        "master.btn_botfather": "⚙️ باز کردن @BotFather",
        "master.btn_cancel": "↩️ انصراف",
        # zikomedia.master: "my bots" screen and the connect-token flow's validation messages
        # (phase 2 of this platform-wide master language -- see PATCH_NOTES_batch10)
        "master.my_bots.empty": "🤖 هنوز رباتی نساخته‌اید.",
        "master.my_bots.title": "🤖 <b>ربات‌های من</b> ({count})\n\nرباتی را برای دیدن آمار و مدیریت انتخاب کنید.",
        "master.token.delete_warning": "\n\n⚠️ پیام توکن حذف نشد؛ لطفاً آن را دستی پاک کنید.",
        "master.token.invalid_format": "❌ این شبیه توکن BotFather نیست (مثل <code>123456:ABC…</code>). دوباره بفرستید یا /cancel.",
        "master.token.rate_limited": "⏳ تعداد تلاش برای اتصال ربات زیاد بود. ۱۰ دقیقه بعد دوباره امتحان کنید.",
        "master.token.checking": "⏳ در حال بررسی توکن با تلگرام…",
        "master.token.reason_invalid": "قالب توکن نامعتبر است.",
        "master.token.reason_rejected": "تلگرام این توکن را قبول نکرد (اشتباه یا باطل شده).",
        "master.token.reason_network": "ارتباط با تلگرام برقرار نشد؛ چند لحظه بعد دوباره بفرستید.",
        "master.token.probe_failed": "❌ {reason}\nدوباره بفرستید یا /cancel.",
        "master.token.is_master_bot": "❌ این توکن را نمی‌شود استفاده کرد (ربات اصلی ZIKO Media است).",
        "master.token.taken": "❌ این ربات قبلاً توسط کاربر دیگری وصل شده است.",
        "master.token.limit_reached": "❌ به سقف تعداد ربات رسیده‌اید. اول یکی از ربات‌هایتان را حذف کنید.",
        "master.token.connected": "✅ <b>مرحله ۲ از ۲ — ربات @{username} وصل شد.</b>\n\nربات خودتان را باز کنید و /start بزنید؛ دکمه‌های مدیریت پایین صفحه ظاهر می‌شوند.\nهر فایلی بفرستید، لینک دانلود می‌گیرید.",
        "master.token.service_off_note": "\n\n⏸ سرویس فایل هنوز توسط مدیر پلتفرم روشن نشده است؛ بعد از روشن شدن خودکار کار می‌کند.",
        "master.token.not_text": "لطفاً توکن را به‌صورت متن بفرستید یا /cancel.",
        "master.btn_open_bot": "↗️ باز کردن @{username}",
        # zikomedia.master: the bot-removal confirmation flow (phase 4 -- see PATCH_NOTES_batch11)
        "master.rm.confirm": "🗑 ربات @{username} از ZIKO Media جدا شود؟\n\nفایل‌ها و لینک‌های فعلی تا زمان انقضا باقی می‌مانند.",
        "master.btn_rm_yes": "✅ بله، جدا کن",
        "master.btn_rm_cancel": "✖️ انصراف",
        "master.rm.done": "ربات جدا شد",
        # zikomedia.master: bot_card's state display + the enable/disable toggle (phase 5 --
        # see PATCH_NOTES_batch12). The stats/plan/stored-language parts of bot_card stay fa-only.
        "master.state.running": "🟢 فعال",
        "master.state.starting": "🟡 در حال راه‌اندازی",
        "master.state.backoff": "🟠 تلاش مجدد",
        "master.state.token_revoked": "🔴 توکن باطل",
        "master.state.stopped": "⚪️ متوقف",
        "master.state.admin_disabled": "🚫 غیرفعال شده توسط مدیر",
        "master.state.paused": "⏸ متوقف",
        "master.btn_toggle_stop": "⏸ توقف ربات",
        "master.btn_toggle_start": "▶️ اجرای ربات",
        "master.toggle.admin_locked": "این ربات توسط مدیر غیرفعال شده است",
        "master.toggle.started": "اجرا شد",
        "master.toggle.stopped": "متوقف شد",
        "master.card.status_line": "⚡️ وضعیت: {state}",
        "master.card.service_off": "⏸ سرویس فایل هنوز روشن نشده است.",
        "master.card.stats_title": "📊 <b>آمار کامل ربات</b>",
        "master.card.users_line": "👥 کاربران: {total:,} (فعال: {active:,})",
        "master.card.banned_line": "🚫 مسدود: {count:,}",
        "master.card.files_line": "📁 فایل‌ها: {count:,}",
        "master.card.downloads_line": "⬇️ دانلودها: {count:,}",
        "master.card.links_line": "🔗 لینک‌های فعال: {count:,}",
        "master.card.storage_line": "💾 فضای سرور: {stored}",
        "master.card.storage_quota_suffix": " از {quota:,} MB",
        "master.card.storage_unlimited_suffix": " (نامحدود)",
        "master.card.file_service_line": "🔌 سرویس فایل ربات: {status}",
        "master.card.on": "🟢 روشن",
        "master.card.off": "🔴 خاموش",
        "master.card.plan_line": "💳 پلن: {name}",
        "master.card.plan_until_suffix": " (تا {date})",
        "master.card.plan_no_expiry_suffix": " (بدون انقضا)",
        "master.card.plan_none": "💳 پلن: — (پیش‌فرض پلتفرم)",
        "master.card.plan_limits_line": "   📏 سقف هر فایل: {file_cap} · سقف هر کاربر: {user_cap}",
        "master.quota.unlimited": "نامحدود",
        "master.btn_upgrade_plan": "💳 ارتقا پلن",
        "master.btn_refresh": "🔄 بروزرسانی",
        "master.btn_delete_bot": "🗑 حذف ربات",
        "master.btn_back_to_my_bots": "↩️ ربات‌های من",
        # setup.* : the platform admin's plan/receipt review screens in zikomedia.setup_panel
        # (platform-wide language, same switch as master.* above -- this panel is reached only
        # by a platform admin, never by a bot owner, so it follows the admin's own language
        # choice rather than any one tenant's per-bot language). See PATCH_NOTES_batch21.
        "setup.plans.title": "📦 <b>پلن‌ها</b>",
        "setup.plans.empty": "هنوز پلنی تعریف نشده است.",
        "setup.plans.row": "{active_icon} <b>{name}</b> — {price:,} تومان — {quota} — {duration}",
        "setup.plans.limits_suffix": "\n   📏 سقف هر فایل: {file_cap} · سقف هر کاربر: {user_cap}",
        "setup.plans.duration_unlimited": "بدون انقضا",
        "setup.plans.btn_deactivate": "🚫 غیرفعال کردن",
        "setup.plans.btn_activate": "✅ فعال کردن",
        "setup.plans.btn_limits": "📏 سقف‌ها",
        "setup.plans.btn_new": "➕ پلن جدید",
        "setup.receipts.title": "🧾 <b>رسیدهای در انتظار</b> ({count})",
        "setup.receipts.empty": "🧾 رسید در انتظار بررسی وجود ندارد.",
        "setup.receipts.pick_hint": "برای دیدن عکس رسید و تأیید/رد، یکی را انتخاب کنید:",
        "setup.receipts.row": "#{id} — {amount:,} تومان — {date}",
        "setup.create_plan.saved": "✅ پلن ساخته شد.",
        "setup.plan_limits.saved": "✅ سقف‌ها ذخیره شد.",
        "setup.plan_limits.not_found": "❌ این پلن دیگر پیدا نشد.",
    },
    "en": {
        "error.too_large": "❌ File is larger than allowed (max {limit_mb} MB).",
        "error.quota": "❌ This bot's storage is full (limit {quota_mb} MB). Delete some old files.",
        "error.suspended": "⛔️ This bot's file service is temporarily disabled.",
        "error.telegram": "⚠️ Could not fetch the file from Telegram. Please resend it shortly.",
        "error.storage": "⚠️ Could not store the file. Please try again.",
        "error.empty": "❌ The file is empty.",
        "error.unsupported": "❌ This message type is not supported. Send a document, video, audio, photo, sticker or GIF.",
        "error.banned": "⛔️ Your access to this bot's file service has been blocked.",
        "error.rate": "⏳ Too many uploads. Please wait a minute.",
        "bot.service_off": "⏸ The file service is temporarily off. Please try again shortly.",
        "bot.cancelled": "✖️ Cancelled.",
        "bot.password_too_many_tries": "⏳ Too many attempts. Please try again in 10 minutes.",
        "bot.password_wrong": "❌ Wrong password. Send it again or /cancel.",
        "bot.receiving": "⏳ Receiving and storing the file…",
        "bot.no_files_yet": "📭 No files stored yet. Send a file to get a link.",
        "bot.panel_link_intro": "🖥 One-time login link for the file management panel (valid 10 minutes):",
        "bot.panel_link_warning": "Do not send this link to anyone.",
        "state.not_found": "❌ This link was not found.",
        "state.revoked": "⛔️ This link has been revoked.",
        "state.deleted": "🗑 This file has been deleted.",
        "state.expired": "⌛️ This link has expired.",
        "state.exhausted": "🚫 This link's download limit has been reached.",
        "state.suspended": "⏸ This service is temporarily disabled.",
        "state.banned": "⛔️ Your access to this bot has been blocked.",
        "delivery.join_button": "📢 Join {title}",
        "delivery.joined_button": "✅ I joined",
        "master.welcome": "Welcome to <b>ZIKO Media</b> 👋\n\nHere you can build your own upload bot in a few minutes 👇\n\n➕ <b>Create new bot</b> — set up a bot in 3 steps\n🤖 <b>My bots</b> — manage and see stats for your bots\n📖 <b>Help</b> — step-by-step guide\n\n⚠️ <b>Please read before creating a bot:</b>\n• You are responsible for your bot's files and content.\n• Protect your bot token and never share it with anyone.",
        "master.connect_help": "➕ <b>Create a new bot — 3 easy steps:</b>\n\n1️⃣ Go to <b>@BotFather</b> and create a bot with <code>/newbot</code>.\n2️⃣ <b>Copy</b> the token BotFather gives you.\n3️⃣ <b>Send the token here</b> — I'll check and register it ✅\n\n💡 If you already have a bot and got a new token, sending the new token updates that same bot.\n🔒 The token message is deleted immediately and the token is stored encrypted. To cancel: /cancel",
        "master.help": "📖 <b>Help</b>\n\n<b>Creating a bot</b>\n1. Tap \"➕ Create new bot\".\n2. Create a bot in @BotFather with <code>/newbot</code> and copy the token.\n3. Send the token here.\n\n<b>Usage</b>\nOpen your own bot and send /start. Using the buttons at the bottom:\n⬆️ Upload file · 📂 Bulk upload · 📊 Stats · 📢 Broadcast · ⚙️ Settings · 🚫 Off/On\n\nSend any file to get a secure download link. Password, expiry and download limit for links are set from the web panel (/panel).",
        "master.btn_connect": "➕ Create new bot",
        "master.btn_mine": "🤖 My bots",
        "master.btn_help": "📖 Help",
        "master.btn_menu": "↩️ Menu",
        "master.btn_admin_files": "📁 File & link settings (admin)",
        "master.btn_botfather": "⚙️ Open @BotFather",
        "master.btn_cancel": "↩️ Cancel",
        "master.my_bots.empty": "🤖 You haven't created a bot yet.",
        "master.my_bots.title": "🤖 <b>My bots</b> ({count})\n\nPick a bot to see its stats and manage it.",
        "master.token.delete_warning": "\n\n⚠️ The token message wasn't deleted; please delete it manually.",
        "master.token.invalid_format": "❌ This doesn't look like a BotFather token (like <code>123456:ABC…</code>). Send it again or /cancel.",
        "master.token.rate_limited": "⏳ Too many bot connection attempts. Try again in 10 minutes.",
        "master.token.checking": "⏳ Checking the token with Telegram…",
        "master.token.reason_invalid": "The token format is invalid.",
        "master.token.reason_rejected": "Telegram rejected this token (wrong or revoked).",
        "master.token.reason_network": "Couldn't reach Telegram; please resend it shortly.",
        "master.token.probe_failed": "❌ {reason}\nSend it again or /cancel.",
        "master.token.is_master_bot": "❌ This token can't be used (it's ZIKO Media's own main bot).",
        "master.token.taken": "❌ This bot has already been connected by another user.",
        "master.token.limit_reached": "❌ You've reached your bot limit. Remove one of your bots first.",
        "master.token.connected": "✅ <b>Step 2 of 2 — bot @{username} connected.</b>\n\nOpen your own bot and send /start; the management buttons will appear at the bottom.\nSend any file to get a download link.",
        "master.token.service_off_note": "\n\n⏸ The file service hasn't been turned on by the platform admin yet; it will work automatically once it is.",
        "master.token.not_text": "Please send the token as text, or /cancel.",
        "master.btn_open_bot": "↗️ Open @{username}",
        "master.rm.confirm": "🗑 Disconnect bot @{username} from ZIKO Media?\n\nExisting files and links will remain until they expire.",
        "master.btn_rm_yes": "✅ Yes, disconnect",
        "master.btn_rm_cancel": "✖️ Cancel",
        "master.rm.done": "Bot disconnected",
        "master.state.running": "🟢 Running",
        "master.state.starting": "🟡 Starting",
        "master.state.backoff": "🟠 Retrying",
        "master.state.token_revoked": "🔴 Token revoked",
        "master.state.stopped": "⚪️ Stopped",
        "master.state.admin_disabled": "🚫 Disabled by admin",
        "master.state.paused": "⏸ Paused",
        "master.btn_toggle_stop": "⏸ Stop bot",
        "master.btn_toggle_start": "▶️ Start bot",
        "master.toggle.admin_locked": "This bot has been disabled by the admin",
        "master.toggle.started": "Started",
        "master.toggle.stopped": "Stopped",
        "master.card.status_line": "⚡️ Status: {state}",
        "master.card.service_off": "⏸ The file service hasn't been turned on yet.",
        "master.card.stats_title": "📊 <b>Full bot stats</b>",
        "master.card.users_line": "👥 Users: {total:,} (active: {active:,})",
        "master.card.banned_line": "🚫 Banned: {count:,}",
        "master.card.files_line": "📁 Files: {count:,}",
        "master.card.downloads_line": "⬇️ Downloads: {count:,}",
        "master.card.links_line": "🔗 Active links: {count:,}",
        "master.card.storage_line": "💾 Server storage: {stored}",
        "master.card.storage_quota_suffix": " of {quota:,} MB",
        "master.card.storage_unlimited_suffix": " (unlimited)",
        "master.card.file_service_line": "🔌 Bot's file service: {status}",
        "master.card.on": "🟢 On",
        "master.card.off": "🔴 Off",
        "master.card.plan_line": "💳 Plan: {name}",
        "master.card.plan_until_suffix": " (until {date})",
        "master.card.plan_no_expiry_suffix": " (no expiry)",
        "master.card.plan_none": "💳 Plan: — (platform default)",
        "master.card.plan_limits_line": "   📏 Per-file cap: {file_cap} · Per-user cap: {user_cap}",
        "master.quota.unlimited": "Unlimited",
        "master.btn_upgrade_plan": "💳 Upgrade plan",
        "master.btn_refresh": "🔄 Refresh",
        "master.btn_delete_bot": "🗑 Delete bot",
        "master.btn_back_to_my_bots": "↩️ My bots",
        "setup.plans.title": "📦 <b>Plans</b>",
        "setup.plans.empty": "No plan has been defined yet.",
        "setup.plans.row": "{active_icon} <b>{name}</b> — {price:,} toman — {quota} — {duration}",
        "setup.plans.limits_suffix": "\n   📏 Per-file cap: {file_cap} · Per-user cap: {user_cap}",
        "setup.plans.duration_unlimited": "No expiry",
        "setup.plans.btn_deactivate": "🚫 Deactivate",
        "setup.plans.btn_activate": "✅ Activate",
        "setup.plans.btn_limits": "📏 Limits",
        "setup.plans.btn_new": "➕ New plan",
        "setup.receipts.title": "🧾 <b>Pending receipts</b> ({count})",
        "setup.receipts.empty": "🧾 No receipt is waiting for review.",
        "setup.receipts.pick_hint": "Pick one to see the receipt photo and approve/reject it:",
        "setup.receipts.row": "#{id} — {amount:,} toman — {date}",
        "setup.create_plan.saved": "✅ Plan created.",
        "setup.plan_limits.saved": "✅ Limits saved.",
        "setup.plan_limits.not_found": "❌ This plan was not found anymore.",
    },
}


def t(key: str, lang: str = DEFAULT_LANGUAGE, **kwargs: object) -> str:
    """Looks up ``key`` in ``lang``'s catalog, falling back to ``fa`` (never raises for a missing
    key or an unsupported language -- a missing translation must degrade to the original text,
    not crash a bot handler or show the user a raw key)."""
    table = _CATALOG.get(lang) or _CATALOG[DEFAULT_LANGUAGE]
    template = table.get(key) or _CATALOG[DEFAULT_LANGUAGE].get(key, key)
    try:
        return template.format(**kwargs)
    except (KeyError, IndexError):
        return template


# ---------------------------------------------------------------------- platform-wide language
# A single admin-chosen language for the master bot's own pre-connect screens (master.welcome /
# master.connect_help / master.help), shown before any specific child bot is picked and therefore
# not tied to any one tenant's (per-bot) ``settings.language``. Persisted as a tiny JSON file in
# the data directory, independent of zikomedia.config/runtime_config (those are specific to the
# files subsystem and are unavailable whenever that subsystem is turned off, while the master
# bot's own menu works regardless).
PLATFORM_LANGUAGE_FILE = "platform-language.json"


def platform_language_path(data_dir):
    from pathlib import Path
    return Path(data_dir) / PLATFORM_LANGUAGE_FILE


def load_platform_language(data_dir) -> str:
    """The admin-chosen platform language, or DEFAULT_LANGUAGE when unset, unreadable, or
    invalid (never raises)."""
    import json
    try:
        raw = json.loads(platform_language_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_LANGUAGE
    lang = raw.get("language") if isinstance(raw, dict) else None
    return lang if lang in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def save_platform_language(data_dir, lang: str) -> None:
    """Atomically persists ``lang`` as the platform-wide language. Raises ValueError for an
    unsupported language (never silently stores an invalid value)."""
    import json
    import os
    import secrets
    if lang not in SUPPORTED_LANGUAGES:
        raise ValueError(f"unsupported language: {lang!r}")
    path = platform_language_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{PLATFORM_LANGUAGE_FILE}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"language": lang}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise
