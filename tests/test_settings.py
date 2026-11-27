from __future__ import annotations

from pathlib import Path

import pytest

from zikomedia.logs import redact
from zikomedia.settings import SettingsError, load_settings, parse_env_file

TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1"


def test_valid_settings() -> None:
    s = load_settings({"ZM_BOT_TOKEN": TOKEN, "ZM_ADMIN_IDS": "1, 2", "ZM_DATA_DIR": "/tmp/zm"})
    assert s.admin_ids == frozenset({1, 2}) and s.data_dir == Path("/tmp/zm")
    assert s.database_path.parent == Path("/tmp/zm") and TOKEN not in repr(s)


@pytest.mark.parametrize("env", [
    {"ZM_ADMIN_IDS": "1"}, {"ZM_BOT_TOKEN": "bad", "ZM_ADMIN_IDS": "1"},
    {"ZM_BOT_TOKEN": TOKEN, "ZM_ADMIN_IDS": ""}, {"ZM_BOT_TOKEN": TOKEN, "ZM_ADMIN_IDS": "x"},
    {"ZM_BOT_TOKEN": TOKEN, "ZM_ADMIN_IDS": "1", "ZM_LOG_LEVEL": "LOUD"},
])
def test_invalid_settings_never_echo_the_token(env: dict[str, str]) -> None:
    with pytest.raises(SettingsError) as caught:
        load_settings(env)
    assert TOKEN not in str(caught.value)


def test_env_file_parsing_and_redaction() -> None:
    assert parse_env_file('# c\nA=1\nexport B="two"\nbad\n') == {"A": "1", "B": "two"}
    text = f"GET https://api.telegram.org/bot{TOKEN}/getMe token={TOKEN}"
    assert TOKEN not in redact(text) and "[REDACTED" in redact(text)
