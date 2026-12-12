"""`ziko-media status`: read-only summary of the files service for operators."""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path

from zikomedia.config import FilesConfig, FilesConfigError
from zikomedia.migrations import LATEST


def _size(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{value} B"


def per_tenant_usage(db_path: Path) -> dict[int, dict[str, int]]:
    """Per-child-bot file/storage/download counts, read-only (used by the CLI dashboard)."""
    if not db_path.is_file():
        return {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        rows = conn.execute(
            "SELECT t.tenant_id, "
            "(SELECT COUNT(*) FROM files f WHERE f.tenant_id = t.tenant_id AND f.deleted_at IS NULL) AS files, "
            "(SELECT COALESCE(SUM(size), 0) FROM blobs b WHERE b.tenant_id = t.tenant_id AND b.refcount > 0) "
            " AS stored, "
            "(SELECT COALESCE(SUM(downloads), 0) FROM files f WHERE f.tenant_id = t.tenant_id) AS downloads "
            "FROM (SELECT tenant_id FROM tenant_settings UNION SELECT DISTINCT tenant_id FROM files) t"
        ).fetchall()
        return {int(r[0]): {"files": int(r[1]), "stored": int(r[2]), "downloads": int(r[3])} for r in rows}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def collect(values: Mapping[str, str], data_dir: Path) -> dict[str, object]:
    from zikomedia import runtime_config
    values = runtime_config.merged(values, data_dir)  # settings chosen in the Telegram panel win
    try:
        config = FilesConfig.from_env(values, data_dir=data_dir)
    except FilesConfigError as exc:
        return {"enabled": False, "error": str(exc)}
    report: dict[str, object] = {
        "enabled": config.enabled, "public_url": config.public_url, "web_links": config.web_links_reason,
        "bind": f"{config.bind_host}:{config.bind_port}", "storage_dir": str(config.storage_dir),
        "backend": config.backend, "max_file_mb": config.max_file_mb,
        "default_expiry_days": config.default_expiry_days, "tenant_quota_mb": config.tenant_quota_mb,
        "database": str(config.db_path), "schema": None, "schema_expected": LATEST,
    }
    from zikomedia import keystore
    report["keys"] = keystore.describe(config.keys_dir)  # never contains key material
    if not config.db_path.is_file():
        return report
    conn = sqlite3.connect(f"file:{config.db_path}?mode=ro", uri=True, timeout=5)
    try:
        report["schema"] = conn.execute("PRAGMA user_version").fetchone()[0]
        row = conn.execute(
            "SELECT (SELECT COUNT(*) FROM files WHERE deleted_at IS NULL), "
            "(SELECT COALESCE(SUM(size), 0) FROM blobs WHERE refcount > 0), "
            "(SELECT COALESCE(SUM(downloads), 0) FROM files), "
            "(SELECT COALESCE(SUM(bytes_served), 0) FROM files), "
            "(SELECT COUNT(*) FROM links WHERE revoked_at IS NULL), "
            "(SELECT COUNT(DISTINCT tenant_id) FROM files WHERE deleted_at IS NULL)").fetchone()
        report.update(files=row[0], stored_bytes=row[1], downloads=row[2], bandwidth_bytes=row[3],
                      active_links=row[4], tenants_with_files=row[5])
    except sqlite3.Error as exc:
        report["error"] = f"cannot read files database: {type(exc).__name__}"
    finally:
        conn.close()
    return report


DEFAULT_BACKUP_DIR = Path("/var/backups/ziko-media")
BACKUP_STALE_HOURS = 48  # older than this: "stale" (there is no scheduled backup before 1.7.0)


def backup_summary(backup_dir: Path, *, now: float | None = None) -> dict[str, object]:
    """Read-only summary of the backup directory: newest regular backup and its age, counts per
    kind, total size. Never opens an archive. Missing/unreadable directory is reported, not raised."""
    now = time.time() if now is None else now
    report: dict[str, object] = {"dir": str(backup_dir), "state": "none", "regular": 0,
                                 "pre_update": 0, "encrypted_exports": 0, "total_bytes": 0,
                                 "latest": None, "latest_age_hours": None}
    try:
        entries = [p for p in backup_dir.iterdir() if p.is_file()]
    except FileNotFoundError:
        return report
    except OSError as exc:
        report.update(state="unreadable", error=type(exc).__name__)
        return report
    regular = [p for p in entries if p.name.startswith("ziko-media-") and p.name.endswith(".tar.gz")]
    report["regular"] = len(regular)
    report["pre_update"] = sum(1 for p in entries if p.name.startswith("pre-update-ziko-media-")
                               and p.name.endswith(".tar.gz"))
    report["encrypted_exports"] = sum(1 for p in entries if p.name.endswith(".tar.gz.enc"))
    report["total_bytes"] = sum(p.stat().st_size for p in entries if ".tar.gz" in p.name)
    from zikomedia.backups import read_state
    last = read_state(backup_dir)
    if last is not None:  # outcome of the last run (1.6.5-c): ok / failed / skipped_locked
        report["last_run"] = {k: last.get(k) for k in ("state", "at", "stage", "error", "verified")}
    if regular:
        latest = max(regular, key=lambda p: p.stat().st_mtime)
        age = max(0.0, (now - latest.stat().st_mtime) / 3600)
        report.update(latest=latest.name, latest_age_hours=round(age, 1),
                      state="ok" if age <= BACKUP_STALE_HOURS else "stale")
    return report


DEFAULT_TIMER_UNIT = Path("/etc/systemd/system/ziko-media-backup.timer")


def cmd_status(values: Mapping[str, str], data_dir: Path, *, as_json: bool = False,
               backup_dir: Path = DEFAULT_BACKUP_DIR, timer_unit: Path = DEFAULT_TIMER_UNIT) -> int:
    report = collect(values, data_dir)
    report["backups"] = backup_summary(backup_dir)
    report["backups"]["timer_installed"] = timer_unit.is_file()  # type: ignore[index]
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if report.get("error") or _keys_broken(report) else 0
    print("Files service")
    print(f"  enabled           {'yes' if report.get('enabled') else 'no (turn it on in the master bot: /files_setup)'}")
    for key in ("public_url", "web_links", "bind", "backend", "storage_dir", "max_file_mb", "default_expiry_days",
                "tenant_quota_mb"):
        if key in report:
            print(f"  {key:<18}{report[key]}")
    if report.get("schema") is not None:
        print(f"  schema            v{report['schema']} (this release: v{report['schema_expected']})")
        print(f"  files             {report.get('files', 0)} in {report.get('tenants_with_files', 0)} bot(s)")
        print(f"  storage           {_size(int(report.get('stored_bytes', 0)))}")
        print(f"  downloads         {report.get('downloads', 0)} ({_size(int(report.get('bandwidth_bytes', 0)))})")
        print(f"  active links      {report.get('active_links', 0)}")
    keys = report.get("keys")
    if isinstance(keys, dict):
        print("Key store (per-user keys, written by 1.7.0)")
        print(f"  directory         {keys['dir']}")
        if keys["state"] == "absent":
            print("  state             not set up (normal before 1.7.0)")
        elif keys["state"] == "ok":
            print(f"  state             ok, KEK {keys['fingerprint']}, {keys['keys']} key(s), "
                  f"{keys['destroyed']} destroyed")
        else:
            print(f"  state             ERROR: {keys.get('error')}")
    backups = report["backups"]
    assert isinstance(backups, dict)
    print("Backups")
    print(f"  directory         {backups['dir']}")
    print("  daily timer       " + ("installed" if backups.get("timer_installed") else
                                  "NOT INSTALLED - run once: sudo bash /opt/ziko-media/install.sh --update"))
    if backups["state"] == "unreadable":
        print(f"  state             cannot read the directory ({backups.get('error')}); run with sudo")
    elif backups["state"] == "none":
        print("  state             NO BACKUP YET - run: sudo ziko-media backup")
    else:
        note = "" if backups["state"] == "ok" else f"  STALE (older than {BACKUP_STALE_HOURS} h)"
        print(f"  latest            {backups['latest']} ({backups['latest_age_hours']} h ago){note}")
        print(f"  count             {backups['regular']} regular, {backups['pre_update']} pre-update, "
              f"{backups['encrypted_exports']} encrypted export(s), {_size(int(backups['total_bytes']))}")
    last = backups.get("last_run")
    if isinstance(last, dict):
        detail = "" if last.get("state") == "ok" else f" ({last.get('stage') or ''}: {last.get('error') or ''})"
        print(f"  last run          {str(last.get('state')).upper()} at {last.get('at')}{detail}")
    if report.get("error"):
        print(f"  error             {report['error']}")
        return 1
    return 1 if _keys_broken(report) else 0


def _keys_broken(report: Mapping[str, object]) -> bool:
    keys = report.get("keys")
    return isinstance(keys, dict) and keys.get("state") == "error"
