"""W-01 (1.6.7): web download links only for a public https address; Telegram links always."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("aiosqlite")
pytest.importorskip("aiogram")

from files_helpers import make_service, store_blob  # noqa: E402
from zikomedia.bot import link_urls  # noqa: E402
from zikomedia.config import FilesConfig  # noqa: E402

BOT = SimpleNamespace()  # never called: the bot username comes from service.usernames


@pytest.mark.parametrize(("public_url", "expected"), [
    ("http://127.0.0.1:8095", False), ("http://localhost:8095", False),
    ("https://localhost", False), ("https://files.example.com", True)])
def test_web_links_only_for_a_public_https_address(tmp_path: Path, public_url: str, expected: bool) -> None:
    config = FilesConfig.from_env({"ZM_PUBLIC_URL": public_url}, data_dir=tmp_path)
    assert config.web_links is expected
    assert config.web_links_reason.startswith("on" if expected else "off:")


async def test_no_broken_web_link_without_a_public_address(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)  # helper default: http://127.0.0.1:8095
    svc.usernames[101] = "files_bot"
    try:
        record = await store_blob(svc, 101, b"x" * 100, name="a.pdf")
        assert record.web_downloadable
        _link, token = await svc.for_tenant(101).create_link(record.id, created_by=7)
        tg_url, web_url = await link_urls(svc, BOT, 101, record, token)
        assert tg_url == f"https://t.me/files_bot?start={token}"
        assert web_url is None
    finally:
        await svc.store.close()


async def test_web_link_kept_with_a_public_https_address(tmp_path: Path) -> None:
    svc = await make_service(tmp_path, public_url="https://files.example.com")
    svc.usernames[101] = "files_bot"
    try:
        record = await store_blob(svc, 101, b"x" * 100, name="a.pdf")
        _link, token = await svc.for_tenant(101).create_link(record.id, created_by=7)
        tg_url, web_url = await link_urls(svc, BOT, 101, record, token)
        assert tg_url.startswith("https://t.me/files_bot?start=")
        assert web_url == f"https://files.example.com/d/{token}"
    finally:
        await svc.store.close()


def test_status_explains_why_web_links_are_off(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from zikomedia import status
    status.cmd_status({"ZM_ENABLED": "1"}, tmp_path, backup_dir=tmp_path / "b")
    out = capsys.readouterr().out
    assert "web_links" in out and "Telegram delivery only" in out
