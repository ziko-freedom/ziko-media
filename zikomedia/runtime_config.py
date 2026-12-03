"""ZIKO Media settings chosen in the master bot's Telegram panel.

Stored as JSON in the data directory (``files-settings.json``, 0600, written by the service
user), so no root access and no editing of /etc/ziko-media/ziko-media.env is needed. Values from
this file override the same keys from the environment; every value is validated again by
FilesConfig before use.
"""
from __future__ import annotations

import json
import os
import secrets
from collections.abc import Mapping
from pathlib import Path

PANEL_FILE = "files-settings.json"
PANEL_KEYS = frozenset({
    "ZM_ENABLED", "ZM_PUBLIC_URL", "ZM_MAX_MB",
    "ZM_DEFAULT_EXPIRY_DAYS", "ZM_TENANT_QUOTA_MB", "ZM_CARD_NUMBER", "ZM_CARD_HOLDER",
})


def panel_path(data_dir: Path) -> Path:
    return Path(data_dir) / PANEL_FILE


def load(data_dir: Path) -> dict[str, str]:
    """Panel values, or {} when the file is missing or unreadable (never raises)."""
    try:
        raw = json.loads(panel_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: str(v) for k, v in raw.items() if k in PANEL_KEYS and isinstance(v, (str, int))}


def save(data_dir: Path, values: Mapping[str, str]) -> None:
    """Atomically replaces the panel file (only known keys are kept)."""
    clean = {k: str(v) for k, v in values.items() if k in PANEL_KEYS}
    path = panel_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{PANEL_FILE}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(clean, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def merged(environ: Mapping[str, str], data_dir: Path) -> dict[str, str]:
    """Environment with the panel values on top."""
    return {**dict(environ), **load(data_dir)}
