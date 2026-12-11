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
        "state.held": "⏸ این فایل موقتاً در حال بررسی است.",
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
        # setup.* continued: home screen, pickers, review, URL/card prompts, and the on_action
        # handler's short confirmations -- see PATCH_NOTES_batch22.
        "setup.home.title": "📁 <b>ZIKO Media — فایل و لینک دانلود</b>",
        "setup.home.status_line": "وضعیت: {state}",
        "setup.home.state_on": "🟢 فعال",
        "setup.home.state_error": "🔴 خطا",
        "setup.home.state_off": "⚪️ خاموش",
        "setup.home.url_line": "🌐 آدرس عمومی: {url}",
        "setup.home.url_unset": "— تنظیم نشده",
        "setup.home.size_line": "📦 سقف لینک وب: {size}",
        "setup.home.size_bigger_suffix": " (بزرگ‌ترها در تلگرام)",
        "setup.home.expiry_line": "⏳ انقضای پیشفرض: {expiry}",
        "setup.home.quota_line": "💾 سهمیه هر ربات: {quota}",
        "setup.home.card_line": "💳 کارت پرداخت: {card}",
        "setup.home.card_unset": "— تنظیم نشده",
        "setup.home.start_wizard_hint": "برای شروع «🚀 راهاندازی مرحلهای» را بزنید.",
        "setup.btn_wizard": "🚀 راهاندازی مرحلهای",
        "setup.btn_disable": "🔴 خاموش کردن",
        "setup.btn_enable": "🟢 روشن کردن",
        "setup.btn_url": "🌐 آدرس عمومی",
        "setup.btn_size": "📦 سقف لینک وب",
        "setup.btn_expiry": "⏳ انقضا",
        "setup.btn_quota": "💾 سهمیه",
        "setup.btn_card": "💳 کارت پرداخت",
        "setup.btn_check": "🧪 بررسی اتصال",
        "setup.btn_web_panel": "🖥 ورود به پنل وب",
        "setup.btn_plans": "📦 پلنها",
        "setup.btn_receipts": "🧾 رسیدهای در انتظار",
        "setup.btn_back": "↩️ بازگشت",
        "setup.btn_cancel": "↩️ انصراف",
        "setup.btn_retry": "🔁 دوباره",
        "setup.wizard_step": "مرحله {step} از 5\n\n",
        "setup.picker.size.title": "📦 <b>سقف لینک وب</b>\n\nفایل‌های تا این حجم روی سرور ذخیره می‌شوند و لینک دانلود وب هم می‌گیرند. فایل‌های بزرگ‌تر بدون محدودیت حجم، داخل تلگرام تحویل داده می‌شوند.\n\nگزینه‌ی «فقط تلگرام» یعنی هیچ فایلی روی سرور ذخیره نمی‌شود و لینک وب هم ساخته نمی‌شود؛ همه چیز مستقیم در تلگرام ارسال می‌شود.",
        "setup.picker.expiry.title": "⏳ <b>انقضای پیشفرض فایلهای جدید</b>\n\nبعد از این مدت فایل و لینکهایش خودکار پاک میشوند.",
        "setup.picker.quota.title": "💾 <b>سهمیهی فضای هر ربات</b>\n\nهر ربات زیرمجموعه فضای جداگانه دارد.",
        "setup.review.title": "✅ <b>مرور و فعالسازی</b>",
        "setup.review.server_line": "سرور داخلی روی <code>{host}:{port}</code> اجرا میشود؛ آدرس عمومی باید با پروکسی HTTPS به آن برسد.",
        "setup.btn_apply": "🚀 فعالسازی",
        "setup.ask_url.title": "🌐 <b>آدرس عمومی لینکهای دانلود</b>\n\nدامنهای را بفرستید که به این سرور اشاره میکند، مثلاً:\n<code>files.example.com</code>\n\nلینکها به شکل <code>https://دامنه/d/…</code> ساخته میشوند. برای انصراف /cancel.",
        "setup.ask_card.title": "💳 <b>کارت پرداخت (برای رسید کارتبهکارت)</b>\n\nشماره کارت و (اختیاری) نام صاحب کارت را با <code>|</code> جدا کنید:\n<code>6037-9977-1234-5678 | علی رضایی</code>\n\nبرای حذف و خاموش کردن مسیر پرداخت، فقط یک خط تیره <code>-</code> بفرستید.\nبرای انصراف /cancel.",
        "setup.plan_create.help": "➕ <b>پلن جدید</b>\n\nیک پیام با این فرمت بفرستید (هر مقدار با <code>|</code> جدا شود):\n<code>نام پلن | قیمت به تومان | سهمیه به MB | مدت به روز</code>\n\nمثال:\n<code>پلن طلایی | 150000 | 20480 | 30</code>\n\nسهمیه ۰ = نامحدود، مدت ۰ = بدون انقضا (پلن تا غیرفعال شدن توسط مدیر باقی میماند).\nبرای انصراف /cancel.",
        "setup.plan_limits.help": "📏 <b>سقف اختیاری این پلن</b>\n\nعلاوه بر سهمیه کل، می‌توانید سقف هر فایل و سقف هر کاربر (در رباتهای «همهی کاربران») را هم برای این پلن تعیین کنید. این سقفها، در کنار تنظیمات خودِ ربات، به صورت سختگیرانهتر اعمال می‌شوند (نه جایگزین آن).\n\nدو عدد با <code>|</code> جدا بفرستید (MB؛ ۰ = این پلن سقفی اضافه نمیکند):\n<code>سقف هر فایل | سقف هر کاربر</code>\n\nمثال: <code>500 | 0</code>\nبرای انصراف /cancel.",
        "setup.msg.not_text": "لطفاً بهصورت متن بفرستید یا /cancel.",
        "setup.msg.url_not_text": "لطفاً دامنه را بهصورت متن بفرستید یا /cancel.",
        "setup.msg.url_saved": "✅ آدرس ذخیره شد: {url}",
        "setup.msg.url_saved_wizard": "✅ آدرس ثبت شد: {url}",
        "setup.msg.invalid_url": "❌ {reason}\nدوباره بفرستید یا /cancel.",
        "setup.msg.card_cleared": "✅ مسیر پرداخت کارتبهکارت خاموش شد.",
        "setup.msg.card_saved": "✅ کارت پرداخت ذخیره شد.",
        "setup.msg.service_off_alert": "اول سرویس فایل را روشن کنید.",
        "setup.msg.service_off_short": "سرویس خاموش است.",
        "setup.msg.plan_not_found": "پلن پیدا نشد.",
        "setup.msg.plan_toggled": "بهروز شد",
        "setup.msg.invalid_value": "مقدار نامعتبر",
        "setup.msg.value_saved_applied": "ذخیره و اعمال شد",
        "setup.msg.value_saved_error": "ذخیره شد؛ خطا را ببینید",
        "setup.msg.value_stored": "ثبت شد",
        "setup.msg.applying": "در حال فعالسازی…",
        "setup.msg.not_applied": "❌ فعال نشد.\n\n⚠️ {error}",
        "setup.msg.unknown_error": "خطای نامشخص",
        "setup.msg.applied_title": "🎉 <b>ZIKO Media فعال شد.</b>",
        "setup.msg.applied_followup": "حالا یک فایل برای همین ربات بفرستید تا لینک دانلود بگیرید.",
        "setup.msg.applied_domain_pending": "\n\nتا وقتی آدرس عمومی وصل نشود، لینکها ساخته میشوند اما از بیرون باز نمیشوند. بعد از تنظیم پروکسی، «🧪 بررسی اتصال» را بزنید.",
        "setup.btn_back_to_files": "↩️ صفحهی فایلها",
        "setup.msg.toggled_on": "روشن شد",
        "setup.msg.toggled_on_failed": "روشن نشد؛ خطا را ببینید",
        "setup.msg.toggled_off": "خاموش شد",
        "setup.msg.checking": "در حال بررسی…",
        "setup.check.title": "🧪 <b>بررسی اتصال</b>",
        "setup.check.local_on": "✅ سرور داخلی اجرا میشود.",
        "setup.check.local_off": "⚪️ سرویس خاموش است.",
        "setup.panel_link.title": "🖥 لینک ورود یکبار مصرف (۱۰ دقیقه):\n{url}\n\nاین لینک را برای کسی نفرستید.",
        "setup.plan_new.format_error": "❌ فرمت اشتباه است. دقیقاً ۴ مقدار با <code>|</code> جدا کنید یا /cancel.",
        "setup.plan_new.value_error": "❌ قیمت، سهمیه و مدت باید عدد صحیح و نامنفی باشند. دوباره بفرستید یا /cancel.",
        "setup.plan_limits.format_error": "❌ دو عدد صحیح و نامنفی با <code>|</code> جدا بفرستید یا /cancel.",
        # legal commands (bot.py): /privacy, /terms, /paysupport, /delete_my_data
        "legal.privacy": "🔒 <b>حریم خصوصی</b>\n\n"
            "فایلی که برای این ربات می‌فرستید روی سرور مدیر این ربات ذخیره می‌شود تا لینک دانلود بسازد. "
            "شناسه‌ی کاربری تلگرام شما برای شناسایی فایل با شما نگه‌داری می‌شود. رمز لینک دانلود با scrypt هش "
            "می‌شود (برگشت‌ناپذیر است). {storage}\n\n"
            "نظراتی که درباره‌ی فایل‌ها می‌فرستید و سابقه‌ی فعالیت (دانلودها، رسیدهای پرداخت) در گزارش‌های "
            "این ربات ثبت می‌ماند.\n\n"
            "برای حذف فایل‌های خود: /delete_my_data\n"
            "مسئول پردازش این ربات: صاحب ربات (نه ZIKO Media به‌عنوان پلاتفرم).",
        "legal.privacy.storage.encrypted": "فایل‌های تازه روی سرور رمزنگاری‌شده (AES-256-GCM) ذخیره می‌شوند.",
        "legal.privacy.storage.plain": "فایل‌ها روی سرور بدون رمزنگاری ذخیره می‌شوند.",
        "legal.terms": "📜 <b>شرایط استفاده</b>\n\n"
            "این ربات برای ذخیره‌سازی و اشتراک‌گذاری فایل است. مسئولیت محتوای بارگذاری‌شده با خود شماست؛ "
            "ارسال محتوای غیرقانونی یا ناقض حق نشر مجاز نیست. اگر فایلی را نامناسب می‌بینید، از لینک دانلود "
            "همان فایل گزینه‌ی «🚩 گزارش این فایل» را بزنید.\n\n"
            "خدمات تلگرام توسط این ربات ارائه نمی‌شود؛ این یک ابزار مستقل ساخته‌شده با استفاده از Bot API تلگرام است.",
        "legal.paysupport.manual": "💳 <b>پشتیبانی پرداخت</b>\n\n"
            "پرداخت ارتقای پلن در این ربات به‌صورت دستی (کارت‌به‌کارت) انجام می‌شود و توسط سیستم پرداخت داخلی "
            "تلگرام مبادله نمی‌شود.\n\n"
            "برای پیگیری درباره‌ی رسیدی که فرستاده‌اید، مستقیم با صاحب ربات در ارتباط باشید.",
        "legal.paysupport.off": "💳 <b>پشتیبانی پرداخت</b>\n\n"
            "این ربات در حال حاضر هیچ روش پرداخت فعالی ندارد.\n\n"
            "برای سوالات درباره صورت‌حساب، مستقیم با صاحب ربات در ارتباط باشید.",
        "legal.delete_my_data.none": "📭 هیچ فایلی در این ربات به نام شما ثبت نشده است؛ چیزی برای حذف نیست.",
        "legal.delete_my_data.confirm": "⚠️ شما {count} فایل فعال در این ربات دارید. با تأیید، همه‌ی آن‌ها حذف و "
            "لینک‌هایشان از کار می‌افتند. سابقه‌ی فعالیت (دانلودها، نظرات، رسیدها) نزد صاحب ربات می‌ماند. ادامه می‌دهید؟",
        "legal.delete_my_data.yes": "✅ بله، حذف کن",
        "legal.delete_my_data.no": "✖️ انصراف",
        "legal.delete_my_data.done": "🗑 {count} فایل و لینک‌هایشان حذف شد.",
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
        "state.held": "⏸ This file is temporarily unavailable while it is reviewed.",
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
        "setup.home.title": "📁 <b>ZIKO Media — Files & download links</b>",
        "setup.home.status_line": "Status: {state}",
        "setup.home.state_on": "🟢 On",
        "setup.home.state_error": "🔴 Error",
        "setup.home.state_off": "⚪️ Off",
        "setup.home.url_line": "🌐 Public address: {url}",
        "setup.home.url_unset": "— not set yet",
        "setup.home.size_line": "📦 Web link cap: {size}",
        "setup.home.size_bigger_suffix": " (bigger files go through Telegram)",
        "setup.home.expiry_line": "⏳ Default expiry: {expiry}",
        "setup.home.quota_line": "💾 Quota per bot: {quota}",
        "setup.home.card_line": "💳 Payment card: {card}",
        "setup.home.card_unset": "— not set yet",
        "setup.home.start_wizard_hint": "Tap “🚀 Step-by-step setup” to get started.",
        "setup.btn_wizard": "🚀 Step-by-step setup",
        "setup.btn_disable": "🔴 Turn off",
        "setup.btn_enable": "🟢 Turn on",
        "setup.btn_url": "🌐 Public address",
        "setup.btn_size": "📦 Web link cap",
        "setup.btn_expiry": "⏳ Expiry",
        "setup.btn_quota": "💾 Quota",
        "setup.btn_card": "💳 Payment card",
        "setup.btn_check": "🧪 Check connectivity",
        "setup.btn_web_panel": "🖥 Open web panel",
        "setup.btn_plans": "📦 Plans",
        "setup.btn_receipts": "🧾 Pending receipts",
        "setup.btn_back": "↩️ Back",
        "setup.btn_cancel": "↩️ Cancel",
        "setup.btn_retry": "🔁 Retry",
        "setup.wizard_step": "Step {step} of 5\n\n",
        "setup.picker.size.title": "📦 <b>Web link size cap</b>\n\nFiles up to this size are stored on the server and also get a web download link. Bigger files are delivered inside Telegram instead.\n\nThe “Telegram only” option means no file is ever stored on the server and no web link is created; everything is still delivered inside Telegram.",
        "setup.picker.expiry.title": "⏳ <b>Default expiry for new files</b>\n\nAfter this time, a file and its links are deleted automatically.",
        "setup.picker.quota.title": "💾 <b>Storage quota per bot</b>\n\nEach child bot gets its own separate quota.",
        "setup.review.title": "✅ <b>Review and go live</b>",
        "setup.review.server_line": "The internal server will run on <code>{host}:{port}</code>; the public address must reach it through an HTTPS proxy.",
        "setup.btn_apply": "🚀 Go live",
        "setup.ask_url.title": "🌐 <b>Public address for download links</b>\n\nSend the domain pointing at this server, e.g.:\n<code>files.example.com</code>\n\nLinks will look like <code>https://domain/d/…</code>. To cancel: /cancel.",
        "setup.ask_card.title": "💳 <b>Payment card (for card-to-card receipts)</b>\n\nSend the card number and (optionally) the holder's name separated by <code>|</code>:\n<code>6037-9977-1234-5678 | John Doe</code>\n\nTo clear and disable the payment path, send a single dash <code>-</code>.\nTo cancel: /cancel.",
        "setup.plan_create.help": "➕ <b>New plan</b>\n\nSend a message in this format (each value separated by <code>|</code>):\n<code>plan name | price in toman | quota in MB | duration in days</code>\n\nExample:\n<code>Gold Plan | 150000 | 20480 | 30</code>\n\nQuota 0 = unlimited, duration 0 = never expires (the plan stays active until an admin deactivates it).\nTo cancel: /cancel.",
        "setup.plan_limits.help": "📏 <b>Custom caps for this plan</b>\n\nOn top of the quota, you can also set a per-file cap and a per-user cap (on “everyone” bots) for this plan. These caps apply retroactively across the plan's tenants (unlike the plan's quota).\n\nSend two numbers separated by <code>|</code> (MB; 0 = this plan adds no cap):\n<code>per-file cap | per-user cap</code>\n\nExample: <code>500 | 0</code>\nTo cancel: /cancel.",
        "setup.msg.not_text": "Please send it as text, or /cancel.",
        "setup.msg.url_not_text": "Please send the domain as text, or /cancel.",
        "setup.msg.url_saved": "✅ Address saved: {url}",
        "setup.msg.url_saved_wizard": "✅ Address stored: {url}",
        "setup.msg.invalid_url": "❌ {reason}\nSend it again or /cancel.",
        "setup.msg.card_cleared": "✅ The card-to-card payment path has been turned off.",
        "setup.msg.card_saved": "✅ Payment card saved.",
        "setup.msg.service_off_alert": "Turn on the file service first.",
        "setup.msg.service_off_short": "The service is off.",
        "setup.msg.plan_not_found": "Plan not found.",
        "setup.msg.plan_toggled": "Updated",
        "setup.msg.invalid_value": "Invalid value",
        "setup.msg.value_saved_applied": "Saved and applied",
        "setup.msg.value_saved_error": "Saved; please check the error",
        "setup.msg.value_stored": "Stored",
        "setup.msg.applying": "Going live…",
        "setup.msg.not_applied": "❌ Could not go live.\n\n⚠️ {error}",
        "setup.msg.unknown_error": "Unknown error",
        "setup.msg.applied_title": "🎉 <b>ZIKO Media is live.</b>",
        "setup.msg.applied_followup": "Now send any file to this bot to get a download link.",
        "setup.msg.applied_domain_pending": "\n\nLinks are created even while the address isn't reachable yet, but they won't work until it is. After configuring the proxy, tap “🧪 Check connectivity”.",
        "setup.btn_back_to_files": "↩️ Back to files",
        "setup.msg.toggled_on": "Started",
        "setup.msg.toggled_on_failed": "Did not start; please check the error",
        "setup.msg.toggled_off": "Stopped",
        "setup.msg.checking": "Checking…",
        "setup.check.title": "🧪 <b>Connectivity check</b>",
        "setup.check.local_on": "✅ The internal server is running.",
        "setup.check.local_off": "⚪️ The service is off.",
        "setup.panel_link.title": "🖥 One-time login link for the web panel (valid 10 minutes):\n{url}\n\nDo not send this link to anyone.",
        "setup.plan_new.format_error": "❌ Wrong format. Send exactly 4 values separated by <code>|</code>, or /cancel.",
        "setup.plan_new.value_error": "❌ Price, quota and duration must be valid, non-negative numbers. Send it again or /cancel.",
        "setup.plan_limits.format_error": "❌ Send two valid, non-negative numbers separated by <code>|</code>, or /cancel.",
        # legal commands (bot.py): /privacy, /terms, /paysupport, /delete_my_data
        "legal.privacy": "🔒 <b>Privacy</b>\n\n"
            "Files you send to this bot are stored on the bot owner's server to generate a download "
            "link. Your Telegram user ID is kept to identify your files. The download-link password is "
            "hashed with scrypt (irreversible). {storage}\n\n"
            "Comments you send about files and activity records (downloads, payment receipts) stay in "
            "this bot's logs.\n\n"
            "To delete your files: /delete_my_data\n"
            "Processor of this bot: the bot owner (not ZIKO Media as a platform).",
        "legal.privacy.storage.encrypted": "New files are stored encrypted on the server (AES-256-GCM).",
        "legal.privacy.storage.plain": "Files are stored on the server without encryption.",
        "legal.terms": "📜 <b>Terms of use</b>\n\n"
            "This bot is for storing and sharing files. You are responsible for the content you upload; "
            "sending illegal or copyright-infringing content is not allowed. If you see an inappropriate "
            "file, use the \"🚩 Report this file\" option on that file's download link.\n\n"
            "Telegram's services are not provided by this bot; it is an independent tool built using "
            "Telegram's Bot API.",
        "legal.paysupport.manual": "💳 <b>Payment support</b>\n\n"
            "Plan upgrade payment in this bot is currently handled manually (card-to-card) and is not "
            "processed through Telegram's own payment system.\n\n"
            "For billing follow-up, contact the bot owner directly.",
        "legal.paysupport.off": "💳 <b>Payment support</b>\n\n"
            "This bot currently has no active payment method.\n\n"
            "For billing questions, contact the bot owner directly.",
        "legal.delete_my_data.none": "📭 No file in this bot is registered under your name; there is nothing to delete.",
        "legal.delete_my_data.confirm": "⚠️ You have {count} active file(s) in this bot. Confirming deletes all of "
            "them and stops their links working. Activity records (downloads, comments, receipts) stay with "
            "the bot owner. Continue?",
        "legal.delete_my_data.yes": "✅ Yes, delete",
        "legal.delete_my_data.no": "✖️ Cancel",
        "legal.delete_my_data.done": "🗑 {count} file(s) and their links were deleted.",
    },
}


def privacy_text(lang: str = DEFAULT_LANGUAGE, *, encrypted: bool) -> str:
    """``legal.privacy`` with the storage sentence matching how THIS server stores files
    (ZM_ENCRYPT_BLOBS) -- a fixed sentence was wrong for one of the two settings (F-11b)."""
    storage = t("legal.privacy.storage.encrypted" if encrypted else "legal.privacy.storage.plain", lang)
    return t("legal.privacy", lang, storage=storage)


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
