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


def _status(svc: object, **values: object) -> None:
    import json
    path = svc.config.db_path.parent / "backup-status.json"  # type: ignore[attr-defined]
    path.write_text(json.dumps(values), encoding="utf-8")


def _ago(hours: float) -> str:
    from datetime import UTC, datetime, timedelta
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


async def test_backup_alert_on_failure_and_staleness_with_cooldown(tmp_path: Path) -> None:
    """1.6.5-c2: a failed or stale (> 36 h since the last VERIFIED backup) backup alerts the
    admins once per 24 h; a fresh good backup resets the cooldown; no file = no alert."""
    svc = await make_service(tmp_path)
    alerts: list[str] = []

    async def notify_admins(text: str) -> None:
        alerts.append(text)

    svc.hooks.notify_admins = notify_admins
    svc.backend.disk_usage = lambda: (0, 50 * 1024 ** 3)  # keep the disk alert out of this test
    try:
        await svc.cleanup_once()
        assert alerts == []  # no backup has run since 1.6.5: nothing to judge
        _status(svc, state="ok", at=_ago(1), last_ok_at=_ago(1))
        await svc.cleanup_once()
        assert alerts == []
        _status(svc, state="failed", stage="verify", at=_ago(0), last_ok_at=_ago(1))
        await svc.cleanup_once()
        await svc.cleanup_once()  # inside the cooldown
        assert len(alerts) == 1 and "verify" in alerts[0]
        _status(svc, state="ok", at=_ago(0), last_ok_at=_ago(0))
        await svc.cleanup_once()  # healthy again: cooldown reset
        _status(svc, state="skipped_locked", at=_ago(0), last_ok_at=_ago(40))
        await svc.cleanup_once()
        assert len(alerts) == 2 and "40" in alerts[1]
    finally:
        await svc.store.close()
