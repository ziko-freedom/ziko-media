"""Setting up ZIKO Media from the master bot: stored panel values, live apply, URL validation."""
from __future__ import annotations

import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("aiosqlite")

from zikomedia import runtime_config  # noqa: E402
from zikomedia.service import FilesController  # noqa: E402


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FakeManager:
    files: Any = None

    def runtime_state(self, _bot_id: int) -> str:
        return "running"


def controller(tmp: Path, **env: str) -> FilesController:
    settings = SimpleNamespace(database_path=tmp / "ziko.sqlite3", admin_ids=frozenset({1}))
    registry = SimpleNamespace(list_tenants=None, set_tenant_enabled=None)
    return FilesController(settings=settings, registry=registry, manager=FakeManager(),
                           environ={"ZM_BIND": f"127.0.0.1:{free_port()}", **env})


def test_panel_file_is_private_and_filtered(tmp_path: Path) -> None:
    runtime_config.save(tmp_path, {"ZM_ENABLED": "1", "BOT_TOKEN": "must-not-be-stored"})
    path = runtime_config.panel_path(tmp_path)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert runtime_config.load(tmp_path) == {"ZM_ENABLED": "1"}
    assert "must-not-be-stored" not in path.read_text(encoding="utf-8")
    assert runtime_config.merged({"ZM_ENABLED": "0", "X": "y"}, tmp_path) == {
        "ZM_ENABLED": "1", "X": "y"}
    path.write_text("{not json", encoding="utf-8")
    assert runtime_config.load(tmp_path) == {}


async def test_off_by_default_then_enabled_live_from_the_panel(tmp_path: Path) -> None:
    ctl = controller(tmp_path)
    assert await ctl.apply() == (False, None) and ctl.current() is None
    running, error = await ctl.update(ZM_ENABLED="1", ZM_PUBLIC_URL="https://files.example.com",
                                      ZM_MAX_MB="10")
    try:
        assert running and error is None
        service = ctl.current()
        assert service is not None and service.config.max_file_mb == 10
        assert service.config.public_url == "https://files.example.com"
        running, _ = await ctl.update(ZM_MAX_MB="5")  # restarts with the new value
        assert running and ctl.current() is not service and ctl.current().config.max_file_mb == 5
        assert (await ctl.update(ZM_ENABLED="0"))[0] is False and ctl.current() is None
    finally:
        await ctl.close()


async def test_invalid_panel_values_keep_the_feature_off_with_a_reason(tmp_path: Path) -> None:
    ctl = controller(tmp_path)
    running, error = await ctl.update(ZM_ENABLED="1", ZM_PUBLIC_URL="http://files.example.com")
    assert not running and "https" in (error or "") and ctl.last_error == error
    await ctl.close()


async def test_port_in_use_is_reported_not_raised(tmp_path: Path) -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        ctl = controller(tmp_path, ZM_BIND=f"127.0.0.1:{port}")
        running, error = await ctl.update(ZM_ENABLED="1", ZM_PUBLIC_URL="https://f.example.com")
        assert not running and "could not start" in (error or "")
        await ctl.close()


def test_url_validation() -> None:
    pytest.importorskip("aiogram")
    from zikomedia.setup_panel import normalize_url
    assert normalize_url("files.example.com") == ("https://files.example.com", None)
    assert normalize_url(" https://Files.Example.com/ ") == ("https://files.example.com", None)
    assert normalize_url("https://f.example.com:8443")[0] == "https://f.example.com:8443"
    for bad in ("", "http://files.example.com", "localhost", "1.2.3.4", "https://x.com/path",
                "https://x.com/?a=1", "https://user:pw@x.com", "nodot"):
        assert normalize_url(bad)[0] is None, bad
