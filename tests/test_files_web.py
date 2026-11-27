"""Download server and web dashboard (aiohttp test server, no network)."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("aiosqlite")
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from zikomedia.web import create_app, parse_range  # noqa: E402
from files_helpers import make_service, store_blob  # noqa: E402

DATA = bytes(range(256)) * 4000


async def client_for(tmp: Path, **overrides: Any) -> tuple[Any, TestClient, list[tuple[int, bool]]]:
    svc = await make_service(tmp, **overrides)
    toggled: list[tuple[int, bool]] = []

    async def list_bots() -> list[dict[str, Any]]:
        return [{"bot_id": 101, "username": "a_bot", "user_id": 7, "enabled": True, "runtime": "running"}]

    async def set_enabled(bot_id: int, enabled: bool) -> None:
        toggled.append((bot_id, enabled))

    svc.hooks.list_bots = list_bots
    svc.hooks.set_bot_enabled = set_enabled
    client = TestClient(TestServer(create_app(svc)))
    await client.start_server()
    return svc, client, toggled


async def login(svc: Any, client: TestClient, *, user_id: int, tenant_id: int) -> str:
    token = (await svc.issue_login_url(user_id=user_id, tenant_id=tenant_id)).split("t=", 1)[1]
    response = await client.get(f"/panel/login?t={token}", allow_redirects=False)
    assert response.status == 303 and "HttpOnly" in response.headers["Set-Cookie"]
    page = await (await client.get("/panel/")).text()
    return re.search(r"name=csrf value='([^']+)'", page).group(1)


def test_parse_range() -> None:
    assert parse_range(None, 100) is None
    assert parse_range("bytes=0-9", 100) == (0, 9)
    assert parse_range("bytes=90-", 100) == (90, 99)
    assert parse_range("bytes=-10", 100) == (90, 99)
    assert parse_range("bytes=95-500", 100) == (95, 99)
    for bad in ("bytes=100-", "bytes=5-1", "bytes=-0", "items=0-1", "bytes=0-1,5-6", "bytes=-"):
        assert parse_range(bad, 100) == "invalid"


async def test_download_full_range_head_and_limit(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA, name="گزارش «نهایی».pdf")
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7, max_downloads=2)
    try:
        page = await client.get(f"/d/{token}")
        assert page.status == 200 and "default-src 'none'" in page.headers["Content-Security-Policy"]
        assert page.headers["X-Content-Type-Options"] == "nosniff"
        head = await client.head(f"/d/{token}/raw")
        assert head.status == 200 and head.headers["Content-Length"] == str(len(DATA))
        full = await client.get(f"/d/{token}/raw")
        assert full.status == 200 and await full.read() == DATA
        assert full.headers["Content-Disposition"].startswith("attachment;")
        assert "filename*=UTF-8''" in full.headers["Content-Disposition"]
        assert str(svc.config.storage_dir) not in str(dict(full.headers))
        part = await client.get(f"/d/{token}/raw", headers={"Range": "bytes=1000-1999"})
        assert part.status == 206 and part.headers["Content-Range"] == f"bytes 1000-1999/{len(DATA)}"
        assert await part.read() == DATA[1000:2000]
        assert (await client.get(f"/d/{token}/raw")).status == 200  # 2nd counted download
        assert (await client.get(f"/d/{token}/raw")).status == 410  # limit 2 reached
        resumed = await client.get(f"/d/{token}/raw", headers={"Range": "bytes=5000-"})
        assert resumed.status == 206 and await resumed.read() == DATA[5000:]  # same client resumes
        bad = await client.get(f"/d/{token}/raw", headers={"Range": "bytes=99999999-"})
        assert bad.status == 416
    finally:
        await client.close()
        await svc.store.close()


async def test_password_flow(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA)
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7, password="pass1234")
    try:
        direct = await client.get(f"/d/{token}/raw", allow_redirects=False)
        assert direct.status == 303 and direct.headers["Location"] == f"/d/{token}"
        wrong = await client.post(f"/d/{token}", data={"password": "nope"}, allow_redirects=False)
        assert wrong.headers["Location"].endswith("?e=1")
        good = await client.post(f"/d/{token}", data={"password": "pass1234"}, allow_redirects=False)
        location = good.headers["Location"]
        assert good.status == 303 and "?g=" in location
        assert await (await client.get(location)).read() == DATA
        forged = location.rsplit(".", 1)[0] + ".deadbeef"
        assert (await client.get(forged, allow_redirects=False)).status == 303
    finally:
        await client.close()
        await svc.store.close()


@pytest.mark.parametrize("state", ["unknown", "revoked", "deleted", "suspended"])
async def test_unusable_links(tmp_path: Path, state: str) -> None:
    svc, client, _ = await client_for(tmp_path)
    files = svc.for_tenant(101)
    file = await store_blob(svc, 101, DATA)
    link, token = await files.create_link(file.id, created_by=7)
    if state == "unknown":
        token = "A" * 32
    elif state == "revoked":
        await files.revoke_link(link.id, actor="t")
    elif state == "deleted":
        await svc.delete_files(files, [file.id], actor="t")
    else:
        await files.update_settings("admin:1", suspended=True)
    try:
        expected = {"unknown": 404, "revoked": 410, "deleted": 410, "suspended": 403}[state]
        assert (await client.get(f"/d/{token}")).status == expected
        assert (await client.get(f"/d/{token}/raw")).status == expected
    finally:
        await client.close()
        await svc.store.close()


async def test_child_owner_is_confined_to_own_tenant(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    mine = await store_blob(svc, 101, b"mine", name="mine.txt")
    theirs = await store_blob(svc, 202, b"theirs", name="theirs.txt")
    try:
        assert (await client.get("/panel/", allow_redirects=False)).status == 303  # not signed in
        csrf = await login(svc, client, user_id=7, tenant_id=101)
        listing = await (await client.get("/panel/files")).text()
        assert "mine.txt" in listing and "theirs.txt" not in listing
        assert (await client.get("/panel/files?tenant=202")).status == 403
        assert (await client.get(f"/panel/files/{theirs.id}")).status == 404
        assert (await client.get("/panel/bots")).status == 403
        r = await client.post("/panel/files/delete", data={"csrf": csrf, "ids": str(theirs.id)},
                              allow_redirects=False)
        assert r.status == 303 and await svc.for_tenant(202).get_file(theirs.id) is not None
        r = await client.post("/panel/files/delete", data={"csrf": csrf, "tenant": "202", "ids": str(theirs.id)},
                              allow_redirects=False)
        assert r.status == 403
        assert (await client.post("/panel/files/delete", data={"ids": str(mine.id)})).status == 403  # no CSRF
        r = await client.post("/panel/files/delete", data={"csrf": csrf, "ids": str(mine.id)},
                              headers={"Origin": "https://evil.example"})
        assert r.status == 403
        for page in ("links", "users", "storage", "analytics", "expiration", "settings", "logs", "security"):
            assert (await client.get(f"/panel/{page}")).status == 200, page
        created = await client.post(f"/panel/files/{mine.id}/link",
                                    data={"csrf": csrf, "days": "3", "limit": "5", "password": ""})
        assert "/d/" in await created.text()
        await client.post("/panel/settings", data={
            "csrf": csrf, "enabled": "1", "upload_policy": "everyone", "max_file_mb": "9999",
            "default_expiry_days": "7", "brand_name": "Shop", "delete_original": "0", "quota_mb": "1"})
        settings = await svc.for_tenant(101).settings()
        assert settings.upload_policy == "everyone" and settings.max_file_mb == svc.config.max_file_mb
        assert settings.custom_quota_mb is None  # only platform admins may change quotas
        assert (await client.post("/panel/files/delete", data={"csrf": csrf, "ids": str(mine.id)})).status == 200
        assert await svc.for_tenant(101).get_file(mine.id) is None
        await client.post("/panel/logout", data={"csrf": csrf})
        assert (await client.get("/panel/", allow_redirects=False)).status == 303
    finally:
        await client.close()
        await svc.store.close()


async def test_platform_admin_manages_all_tenants(tmp_path: Path) -> None:
    svc, client, toggled = await client_for(tmp_path)
    await store_blob(svc, 101, b"theirs", name="theirs.txt")
    try:
        csrf = await login(svc, client, user_id=1, tenant_id=0)
        overview = await (await client.get("/panel/")).text()
        assert "@a_bot" in overview
        assert "theirs.txt" in await (await client.get("/panel/files?tenant=101")).text()
        assert (await client.get("/panel/bots")).status == 200
        await client.post("/panel/bots/toggle", data={"csrf": csrf, "bot": "101", "enable": "0"})
        assert toggled == [(101, False)]
        await client.post("/panel/tenants/suspend", data={"csrf": csrf, "tenant": "101", "suspend": "1"})
        assert (await svc.for_tenant(101).settings()).suspended
        assert any(a["action"] == "bot.suspend" for a in await svc.store.audit_global())
    finally:
        await client.close()
        await svc.store.close()


async def test_login_link_is_single_use(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    try:
        token = (await svc.issue_login_url(user_id=7, tenant_id=101)).split("t=", 1)[1]
        assert (await client.get(f"/panel/login?t={token}", allow_redirects=False)).status == 303
        assert (await client.get(f"/panel/login?t={token}", allow_redirects=False)).status == 403
    finally:
        await client.close()
        await svc.store.close()
