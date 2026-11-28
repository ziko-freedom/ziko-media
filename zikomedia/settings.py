"""Process settings from the environment (systemd EnvironmentFile /etc/ziko-media/ziko-media.env).

    ZM_BOT_TOKEN          master bot token from @BotFather (required)
    ZM_ADMIN_IDS          numeric Telegram user IDs of platform admins (required)
    ZM_DATA_DIR           data directory (default /var/lib/ziko-media)
    ZM_LOG_LEVEL          DEBUG, INFO, WARNING or ERROR (default INFO)
    ZM_MAX_BOTS_PER_USER  child bots a regular user may connect (default 1; admins unlimited)

File settings (ZM_ENABLED, ZM_PUBLIC_URL, ...) are described in zikomedia/config.py; they are
normally chosen in the master bot (/files_setup).
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from zikomedia.numbers import is_uint

DEFAULT_ENV_FILE = Path("/etc/ziko-media/ziko-media.env")
DEFAULT_DATA_DIR = Path("/var/lib/ziko-media")
BOT_TOKEN_RE = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{30,64}$")
_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})


class SettingsError(ValueError):
    """Invalid configuration; the message never contains a secret value."""


@dataclass(frozen=True, slots=True)
class Settings:
    bot_token: str = field(repr=False)
    admin_ids: frozenset[int]
    data_dir: Path
    log_level: str = "INFO"
    max_bots_per_user: int = 1

    @property
    def database_path(self) -> Path:
        """Anchor inside the data directory (its parent is what the files service uses)."""
        return self.data_dir / "ziko-media.sqlite3"


def parse_env_file(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def read_env_file(path: Path) -> dict[str, str]:
    try:
        return parse_env_file(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return {}


def parse_admin_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in re.split(r"[,;\s]+", raw.strip()):
        if not part:
            continue
        if not is_uint(part) or int(part) <= 0:
            raise SettingsError(f"ZM_ADMIN_IDS contains an invalid entry: {part!r}")
        ids.add(int(part))
    if not ids:
        raise SettingsError("ZM_ADMIN_IDS must contain at least one numeric Telegram user ID")
    return frozenset(ids)


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    env = dict(os.environ if environ is None else environ)
    if environ is None:
        file_values = read_env_file(Path(env.get("ZM_ENV_FILE", str(DEFAULT_ENV_FILE))))
        env = {**file_values, **env}
    token = env.get("ZM_BOT_TOKEN", "").strip()
    if not BOT_TOKEN_RE.fullmatch(token):
        raise SettingsError("ZM_BOT_TOKEN is missing or has an invalid format")
    level = (env.get("ZM_LOG_LEVEL") or "INFO").strip().upper()
    if level not in _LEVELS:
        raise SettingsError("ZM_LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
    raw_max = (env.get("ZM_MAX_BOTS_PER_USER") or "1").strip()
    if not is_uint(raw_max) or int(raw_max) > 100:
        raise SettingsError("ZM_MAX_BOTS_PER_USER must be between 0 and 100")
    return Settings(
        bot_token=token,
        admin_ids=parse_admin_ids(env.get("ZM_ADMIN_IDS", "")),
        data_dir=Path((env.get("ZM_DATA_DIR") or str(DEFAULT_DATA_DIR)).strip()).expanduser(),
        log_level=level,
        max_bots_per_user=int(raw_max),
    )
