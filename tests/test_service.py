"""FilesService.cleanup_once: disk-space admin alert (no network, no real Telegram)."""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from files_helpers import make_service  # noqa: E402


async def test_low_disk_alerts_admins_once_then_cools_down(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    alerts: list[str] = []

    async def notify_admins(text: str) -> None:
        alerts.append(text)

    svc.hooks.notify_admins = notify_admins
    try:
        svc.backend.disk_usage = lambda: (0, 500 * 1024 * 1024)  # 500 MB free: below the alert line
        await svc.cleanup_once()
        assert len(alerts) == 1

        await svc.cleanup_once()  # still low, but inside the cooldown window
        assert len(alerts) == 1

        svc.backend.disk_usage = lambda: (0, 5 * 1024 * 1024 * 1024)  # recovers
        await svc.cleanup_once()
        assert len(alerts) == 1  # no alert for recovering

        svc.backend.disk_usage = lambda: (0, 500 * 1024 * 1024)  # drops low again
        await svc.cleanup_once()
        assert len(alerts) == 2  # the cooldown reset when it recovered, so this alerts again
        assert "500" in alerts[-1]
    finally:
        await svc.close()


async def test_no_alert_hook_means_no_crash(tmp_path: Path) -> None:
    """Without an admin bot wired up (hooks.notify_admins left unset), cleanup must still run."""
    svc = await make_service(tmp_path)
    try:
        svc.backend.disk_usage = lambda: (0, 1)  # as low as it gets
        result = await svc.cleanup_once()
        assert isinstance(result, dict)
    finally:
        await svc.close()
