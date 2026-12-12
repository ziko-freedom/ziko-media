# AUDIT — ZIKO Media 1.6.7

## 1. شناسنامه
- پایه: `v1.6.6` روی `f6e7d3c` (VERIFIED روی sbbahor2، 2026-12-12 18:47، working tree تمیز، branch main)
- نسخه: 1.6.7 (`__version__` و `pyproject.toml` هر دو 1.6.7)
- نوع: وصلهی کوچک، بدون migration (schema 13 دستنخورده)
- وضعیت انتشار: **هنوز روی GitHub نیست** (تا اجرای دستورهای انتشار)

## 2. تغییرات
| ID | تغییر | فایلها |
|---|---|---|
| W-01 | لینک وب «دانلود مستقیم» فقط وقتی `ZM_PUBLIC_URL` یک https عمومی باشد ساخته میشود (نه loopback/localhost). در غیر این صورت فقط لینک تلگرامی؛ `status` دلیل را نشان میدهد (`web_links`) | config.py، bot.py، child.py، status.py |
| D-01 | حذف اتصال خودکار Caddy از CLI | cli.py |
| D-02 | توضیحات دامنه در README اختیاری شد | README.md |
| T | تستهای جدید W-01 | tests/test_web_links.py، tests/test_project.py |

## 3. سازگاری و Rollback
بدون migration؛ برگشت به v1.6.6 با `sudo ziko-media update --rollback` / `install.sh --rollback` امن است.

## 4. اثر روی Production (sbbahor2)
`ZM_PUBLIC_URL` روی سرور خالی است ⇒ تا الان لینک پیشفرض `http://127.0.0.1:8095` به کاربر داده میشد (W-01 واقعی بود). بعد از 1.6.7 فقط لینک تلگرامی داده میشود.

## 5. بررسی نشده
- نصب از صفر، restore/rollback واقعی (R-01)
- اجرای کامل CI برای 1.6.7 (تا push انجام نشود)
- اینکه بستهی ZIP دقیقاً روی f6e7d3c اعمال میشود: با `git status` بعد از unzip بررسی میشود (فقط ۱۰ فایل باید تغییر کند)

## 6. بعدی
1.7.0: P-01/P-02 (گزارشها و مدیریت لینک داخل تلگرام)، migration 14، امضای تگ.
