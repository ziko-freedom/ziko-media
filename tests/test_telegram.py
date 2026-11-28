"""Bot factory: Telegram cloud vs local Bot API server, one-time cloud logOut."""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("aiogram")

from zikomedia.config import FilesConfig, FilesConfigError  # noqa: E402
from zikomedia.telegram import BotFactory  # noqa: E402

TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1"


class Cloud:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls = 0
        self.error = error

    async def log_out(self) -> bool:
        self.calls += 1
        if self.error:
            raise self.error
        return True


def test_cloud_by_default(tmp_path: Path) -> None:
    factory = BotFactory.from_env({}, data_dir=tmp_path)
    assert not factory.local and factory.session() is None


def test_local_server_session(tmp_path: Path) -> None:
    factory = BotFactory.from_env({"ZM_BOT_API_URL": "http://127.0.0.1:8081"}, data_dir=tmp_path)
    assert factory.local
    session = factory.session()
    assert session.api.is_local and "127.0.0.1:8081" in session.api.base


async def test_logout_happens_once(tmp_path: Path) -> None:
    factory = BotFactory("http://127.0.0.1:8081", tmp_path / "bot-api", tmp_path)
    cloud = Cloud()
    await factory.prepare(TOKEN, 123456789, cloud=cloud)
    await factory.prepare(TOKEN, 123456789, cloud=cloud)
    assert cloud.calls == 1 and factory.logged_out() == {123456789}


async def test_network_errors_are_retried_next_time(tmp_path: Path) -> None:
    class TelegramNetworkError(Exception):
        pass
    factory = BotFactory("http://127.0.0.1:8081", tmp_path / "bot-api", tmp_path)
    await factory.prepare(TOKEN, 1, cloud=Cloud(TelegramNetworkError("down")))
    assert factory.logged_out() == set()
    await factory.prepare(TOKEN, 1, cloud=Cloud(RuntimeError("Logged out")))  # already logged out: fine
    assert factory.logged_out() == {1}


async def test_cloud_mode_never_logs_out(tmp_path: Path) -> None:
    cloud = Cloud()
    await BotFactory("", None, tmp_path).prepare(TOKEN, 1, cloud=cloud)
    assert cloud.calls == 0


def test_web_limit_follows_the_server(tmp_path: Path) -> None:
    assert FilesConfig.from_env({}, data_dir=tmp_path).max_file_mb == 20
    assert FilesConfig.from_env({"ZM_MAX_MB": "500"}, data_dir=tmp_path).max_file_mb == 20  # cloud cap
    local = FilesConfig.from_env({"ZM_BOT_API_URL": "http://127.0.0.1:8081"}, data_dir=tmp_path)
    assert local.max_file_mb == 2000 and local.bot_api_url == "http://127.0.0.1:8081"
    assert FilesConfig.from_env({"ZM_TENANT_QUOTA_MB": "0"}, data_dir=tmp_path).tenant_quota_mb == 0
    with pytest.raises(FilesConfigError):
        FilesConfig.from_env({"ZM_BOT_API_URL": "ftp://x"}, data_dir=tmp_path)
