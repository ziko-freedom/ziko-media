"""`ziko-media status`: read-only summary of the files service for operators."""
from __future__ import annotations

import json
import sqlite3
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
        "enabled": config.enabled, "public_url": config.public_url,
        "bind": f"{config.bind_host}:{config.bind_port}", "storage_dir": str(config.storage_dir),
        "backend": config.backend, "max_file_mb": config.max_file_mb,
        "default_expiry_days": config.default_expiry_days, "tenant_quota_mb": config.tenant_quota_mb,
        "database": str(config.db_path), "schema": None, "schema_expected": LATEST,
    }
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


def cmd_status(values: Mapping[str, str], data_dir: Path, *, as_json: bool = False) -> int:
    report = collect(values, data_dir)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if report.get("error") else 0
    print("Files service")
    print(f"  enabled           {'yes' if report.get('enabled') else 'no (turn it on in the master bot: /files_setup)'}")
    for key in ("public_url", "bind", "backend", "storage_dir", "max_file_mb", "default_expiry_days",
                "tenant_quota_mb"):
        if key in report:
            print(f"  {key:<18}{report[key]}")
    if report.get("schema") is not None:
        print(f"  schema            v{report['schema']} (this release: v{report['schema_expected']})")
        print(f"  files             {report.get('files', 0)} in {report.get('tenants_with_files', 0)} bot(s)")
        print(f"  storage           {_size(int(report.get('stored_bytes', 0)))}")
        print(f"  downloads         {report.get('downloads', 0)} ({_size(int(report.get('bandwidth_bytes', 0)))})")
        print(f"  active links      {report.get('active_links', 0)}")
    if report.get("error"):
        print(f"  error             {report['error']}")
        return 1
    return 0
