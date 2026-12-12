"""Telegram-side moderation (1.7.0): the same report actions as the web panel's
/panel/reports (web.py::do_resolve_report), so a bot owner never needs the panel for them.

Authorisation is the caller's job AND is re-checked here: ``apply_report_action`` refuses a
report that belongs to another tenant, so a forged callback cannot reach another bot's data.
"""
from __future__ import annotations

from typing import Any

# Same value as web.py::REPORT_AUTO_HIDE_THRESHOLD (a test keeps them equal); defined here so
# the bot does not import the aiohttp web module.
REPORT_AUTO_HIDE_THRESHOLD = 3
ACTIONS = frozenset({"resolve", "dismiss", "disable_link", "delete_file", "release"})


async def apply_report_action(service: Any, *, tenant_id: int, report_id: int, action: str,
                              user_id: int) -> str:
    """Runs one action on one PENDING report of ``tenant_id``. Returns a short Persian result."""
    if action not in ACTIONS:
        return "درخواست نامعتبر بود."
    store = service.store
    report = await store.get_report(int(report_id))
    if report is None or report.tenant_id != int(tenant_id):
        return "این گزارش پیدا نشد."
    if report.status != "pending":
        return "این گزارش قبلاً رسیدگی شده بود."
    actor = f"tg:{user_id}"
    files = service.for_tenant(report.tenant_id)
    if action == "release":
        released = await files.release_file(report.file_id, actor=actor)
        count = await store.dismiss_pending_reports_for_file(
            tenant_id=report.tenant_id, file_id=report.file_id, resolved_by=user_id)
        return f"فایل دوباره در دسترس است؛ {count} گزارش رد شد." if released else f"{count} گزارش رد شد."
    if action == "disable_link":
        await files.revoke_link(report.link_id, actor=actor)
    elif action == "delete_file":
        await service.delete_files(files, [report.file_id], actor=actor)
    dismiss = action == "dismiss"
    result = await store.resolve_report(int(report_id), resolved_by=user_id, dismiss=dismiss)
    if result is None:
        return "این گزارش قبلاً رسیدگی شده بود."
    if dismiss:
        remaining = await store.count_pending_reporters(tenant_id=report.tenant_id, file_id=report.file_id)
        if remaining < REPORT_AUTO_HIDE_THRESHOLD:
            await files.release_file(report.file_id, actor=actor)
        return "گزارش رد شد."
    return {"disable_link": "لینک غیرفعال شد و گزارش بسته شد.",
            "delete_file": "فایل حذف شد و گزارش بسته شد."}.get(action, "گزارش بررسی‌شده علامت‌گذاری شد.")
