"""Download server and web dashboard (aiohttp test server, no network)."""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("aiosqlite")
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from zikomedia.web import FILES_WEB, create_app, parse_range  # noqa: E402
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
    confirm = await client.get(f"/panel/login?t={token}")
    assert confirm.status == 200 and "value=\'" + token in await confirm.text()
    response = await client.post("/panel/login", data={"t": token}, allow_redirects=False)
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
    """max_downloads=2: a full read charges #1; a Range read that is not a genuine resume of an
    interrupted transfer (the full read above completed) charges #2; a third attempt is refused.
    An invalid Range is rejected on its own terms and never consumes a download."""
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
        assert full.status == 200 and await full.read() == DATA  # download #1
        assert full.headers["Content-Disposition"].startswith("attachment;")
        assert "filename*=UTF-8''" in full.headers["Content-Disposition"]
        assert str(svc.config.storage_dir) not in str(dict(full.headers))
        bad = await client.get(f"/d/{token}/raw", headers={"Range": "bytes=99999999-"})
        assert bad.status == 416  # rejected outright; does not spend a download
        part = await client.get(f"/d/{token}/raw", headers={"Range": "bytes=1000-1999"})
        assert part.status == 206 and part.headers["Content-Range"] == f"bytes 1000-1999/{len(DATA)}"
        assert await part.read() == DATA[1000:2000]  # download #2 (the prior transfer had completed)
        assert (await client.get(f"/d/{token}/raw")).status == 410  # limit 2 reached
    finally:
        await client.close()
        await svc.store.close()


async def test_range_request_cannot_bypass_the_download_limit(tmp_path: Path) -> None:
    """A completed (uninterrupted) transfer must not grant a free continuation.

    Previously, any Range request from the same client within a short window skipped the
    download count entirely, so a client could burn the quota on a 1-byte Range request and then
    fetch the rest of the file for free with a second Range request. A resume window is only
    meant for a transfer that was actually cut off mid-stream.
    """
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA)
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7, max_downloads=1)
    try:
        tiny = await client.get(f"/d/{token}/raw", headers={"Range": "bytes=0-0"})
        assert tiny.status == 206 and await tiny.read() == DATA[:1]  # the whole 1-byte range: complete
        rest = await client.get(f"/d/{token}/raw", headers={"Range": "bytes=1-"})
        assert rest.status == 410  # refused: the limit (1) was already spent, and nothing to resume
    finally:
        await client.close()
        await svc.store.close()


async def test_an_interrupted_transfer_can_still_resume_without_a_second_charge(tmp_path: Path) -> None:
    """A genuinely cut-off download (connection dropped mid-stream) may still finish for free.

    Real interruption is simulated directly on the resume window (the same state the server sets
    for a transfer it detects as incomplete), since forcing a real socket drop isn't reliable here.
    """
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA)
    link, token = await svc.for_tenant(101).create_link(file.id, created_by=7, max_downloads=1)
    resume_key = (link.id, "test-client")
    try:
        web_app = client.app[FILES_WEB]
        # Fix the "client identity" the server computes, rather than assume what address the test
        # transport reports as the peer (IPv4 "127.0.0.1" vs IPv6 "::1" differ by environment) --
        # the resume window is keyed on exactly that value.
        web_app.client = lambda request: "test-client"
        first = await client.get(f"/d/{token}/raw", headers={"Range": "bytes=0-0"})
        assert first.status == 206  # spends the only allowed download
        await first.read()
        # The client having read the full body does NOT prove the server's handler finished: it
        # still has its own "finally" block to run as a separately-scheduled coroutine (pop this
        # very key, then await finish_download()), and the client can observe end-of-body before
        # that runs. The key starting absent makes "key not in resume" useless as a finished
        # signal here (it is trivially true from the start) -- wait instead for finish_download's
        # own write to land, which can only happen once everything before it, including the pop,
        # has already executed (same coroutine, no yield point between them).
        for _ in range(200):
            logged = await svc.store._fetchone(
                "SELECT 1 FROM downloads WHERE link_id = ? AND status LIKE 'complete%'", (link.id,))
            if logged is not None:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("server-side cleanup of the completed download never settled")
        web_app.resume[resume_key] = time.time() + 60  # as if that read was interrupted instead
        resumed = await client.get(f"/d/{token}/raw", headers={"Range": "bytes=1-"})
        assert resumed.status == 206 and await resumed.read() == DATA[1:]
    finally:
        await client.close()
        await svc.store.close()


async def test_link_creation_redirects_and_reveals_the_url_only_once(tmp_path: Path) -> None:
    """Post/Redirect/Get: creating a link must redirect (not render 200 directly), and the full
    URL -- shown nowhere else, since only its hash is stored -- must disappear after one view, so
    refreshing the result page never re-shows it and a browser replaying the POST after a
    back-button never silently creates a second link."""
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA)
    try:
        csrf = await login(svc, client, user_id=7, tenant_id=101)
        resp = await client.post(f"/panel/files/{file.id}/link",
                                 data={"csrf": csrf, "days": "3", "limit": "5", "password": ""},
                                 allow_redirects=False)
        assert resp.status == 303
        location = resp.headers["Location"]
        assert "reveal=" in location

        first = await client.get(location)
        first_body = await first.text()
        assert "/d/" in first_body

        second = await client.get(location)
        second_body = await second.text()
        assert "/d/" not in second_body or "لینک ساخته شد" not in second_body

        links = await svc.for_tenant(101).list_links(file_id=file.id)
        assert len(links) == 1  # only the one POST created a link; refreshing did not add another
    finally:
        await client.close()
        await svc.store.close()


async def test_password_flow(tmp_path: Path) -> None:
    """The grant lives only in an HttpOnly cookie scoped to this link's own path, never in a URL
    (not in the redirect Location, not on the download link) -- so it cannot leak through browser
    history, a proxy access log, or a link-preview fetch of a shared URL."""
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA)
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7, password="pass1234")
    try:
        direct = await client.get(f"/d/{token}/raw", allow_redirects=False)
        assert direct.status == 303 and direct.headers["Location"] == f"/d/{token}"
        wrong = await client.post(f"/d/{token}", data={"password": "nope"}, allow_redirects=False)
        assert wrong.headers["Location"].endswith("?e=1")
        good = await client.post(f"/d/{token}", data={"password": "pass1234"}, allow_redirects=False)
        assert good.status == 303
        location = good.headers["Location"]
        assert location == f"/d/{token}/raw" and "g=" not in location  # nothing capability-like in the URL
        set_cookie = good.headers["Set-Cookie"]
        assert "ziko_grant" in set_cookie and "HttpOnly" in set_cookie and f"Path=/d/{token}" in set_cookie
        # the cookie is sent automatically on the next request (same client/cookie jar)
        assert await (await client.get(location)).read() == DATA
        # the landing page's own download link also carries no grant in the URL (check the
        # exact link href, not a bare "g=" substring -- "lang=fa" in the page's own <html> tag
        # would otherwise make that a false positive)
        page = await (await client.get(f"/d/{token}")).text()
        assert f"href='/d/{token}/raw' rel=nofollow" in page
        # a client without the cookie (e.g. a fresh browser session) is refused
        client.session.cookie_jar.clear()
        refused = await client.get(f"/d/{token}/raw", allow_redirects=False)
        assert refused.status == 303 and refused.headers["Location"] == f"/d/{token}"
    finally:
        await client.close()
        await svc.store.close()


async def test_password_attempts_are_capped_across_links_not_just_per_link(tmp_path: Path) -> None:
    """A per-link cap alone lets one client exhaust many links' worth of scrypt checks; the total
    across all links from one client must also be bounded."""
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA)
    tenant = svc.for_tenant(101)
    hit_429 = False
    for i in range(35):
        _link, token = await tenant.create_link(file.id, created_by=7, password=f"pass{i}")
        resp = await client.post(f"/d/{token}", data={"password": "wrong"}, allow_redirects=False)
        if resp.status == 429:
            hit_429 = True
            break
    assert hit_429  # the per-IP limiter (30 per 10 minutes) stops it well before 35 distinct links
    await client.close()
    await svc.store.close()


async def test_password_verification_concurrency_is_bounded(tmp_path: Path) -> None:
    """Many simultaneous checks must not all run scrypt at once; excess requests are refused
    instead of queueing unboundedly behind the shared thread pool."""
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA)
    tenant = svc.for_tenant(101)
    web_app = client.app[FILES_WEB]
    assert web_app.password_slots.acquire("global")
    assert web_app.password_slots.acquire("global")
    try:
        _link, token = await tenant.create_link(file.id, created_by=7, password="pass1234")
        resp = await client.post(f"/d/{token}", data={"password": "pass1234"}, allow_redirects=False)
        assert resp.status == 429  # both of the 2 global slots are already held
    finally:
        web_app.password_slots.release("global")
        web_app.password_slots.release("global")
        await client.close()
        await svc.store.close()


async def test_health_endpoint_needs_no_login(tmp_path: Path) -> None:
    """An external uptime monitor, or the operator's own tooling, must reach this without a
    one-time Telegram login link -- that is the whole point of a health endpoint."""
    svc, client, _ = await client_for(tmp_path)
    try:
        resp = await client.get("/panel/health")
        assert resp.status == 200
        body = await resp.json()
        assert body["status"] == "ok"
        assert body["db_ok"] is True and body["disk_ok"] is True
        # No fleet size or version fingerprint on this unauthenticated endpoint -- an uptime
        # monitor only needs status/db_ok/disk_ok and the HTTP status code (see health_json).
        assert set(body) == {"status", "db_ok", "disk_ok"}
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
        assert settings.upload_policy == "everyone" and settings.max_file_mb == 4000  # capped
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
        assert (await client.post("/panel/login", data={"t": token}, allow_redirects=False)).status == 303
        assert (await client.post("/panel/login", data={"t": token}, allow_redirects=False)).status == 403
    finally:
        await client.close()
        await svc.store.close()


async def test_login_get_does_not_consume_the_token(tmp_path: Path) -> None:
    """A GET (an automated link-preview fetch) must never burn the one-time login token."""
    svc, client, _ = await client_for(tmp_path)
    try:
        token = (await svc.issue_login_url(user_id=7, tenant_id=101)).split("t=", 1)[1]
        for _ in range(3):
            page = await client.get(f"/panel/login?t={token}")
            assert page.status == 200 and "ورود" in await page.text()
        response = await client.post("/panel/login", data={"t": token}, allow_redirects=False)
        assert response.status == 303  # still usable: none of the GETs consumed it
        assert (await client.get(f"/panel/login?t={token}")).status == 403  # now spent
    finally:
        await client.close()
        await svc.store.close()


async def test_bundle_page_and_telegram_only_files(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    svc.usernames[101] = "a_bot"
    files = svc.for_tenant(101)
    one = await store_blob(svc, 101, DATA, name="one.bin")
    two = await store_blob(svc, 101, b"two", name="two.bin")
    _link, token = await files.create_bundle_link([one.id, two.id], created_by=7)
    try:
        page = await (await client.get(f"/d/{token}")).text()
        assert "one.bin" in page and "two.bin" in page and "?i=1" in page and "t.me/a_bot?start=" in page
        assert await (await client.get(f"/d/{token}/raw?i=1")).read() == b"two"
        assert (await client.get(f"/d/{token}/raw?i=5")).status == 404
        big = await files.add_telegram_file(uploader_id=7, size=5 * 1024 ** 3, name="big.mkv", mime="video/mp4",
                                            kind="video", expires_at=None, tg_file_id="TG")
        _l, big_token = await files.create_link(big.id, created_by=7)
        landing = await client.get(f"/d/{big_token}")
        text = await landing.text()
        assert landing.status == 200 and f"t.me/a_bot?start={big_token}" in text and "/raw" not in text
        assert (await client.get(f"/d/{big_token}/raw", allow_redirects=False)).status == 303
    finally:
        await client.close()
        await svc.store.close()


async def test_bundle_max_downloads_is_one_grant_for_the_whole_bundle(tmp_path: Path) -> None:
    """max_downloads=1 on a bundle must allow fetching every item once, not just the first one."""
    svc, client, _ = await client_for(tmp_path)
    client.app[FILES_WEB].client = lambda request: "test-client"  # a fixed, known client identity
    files = svc.for_tenant(101)
    one = await store_blob(svc, 101, b"one-data", name="one.bin")
    two = await store_blob(svc, 101, b"two-data", name="two.bin")
    three = await store_blob(svc, 101, b"three-data", name="three.bin")
    link, token = await files.create_bundle_link([one.id, two.id, three.id], created_by=7, max_downloads=1)
    try:
        r0 = await client.get(f"/d/{token}/raw?i=0")
        assert r0.status == 200 and await r0.read() == b"one-data"
        r1 = await client.get(f"/d/{token}/raw?i=1")
        assert r1.status == 200 and await r1.read() == b"two-data"  # would have been 410 before the fix
        r2 = await client.get(f"/d/{token}/raw?i=2")
        assert r2.status == 200 and await r2.read() == b"three-data"
        # stats landed on the actual files served, not all three on item 0. The per-request
        # finally block that records this can finish a beat after the response body is fully
        # read, so poll briefly instead of asserting on the very next line.
        for _ in range(20):
            f_two, f_three = await files.get_file(two.id), await files.get_file(three.id)
            if f_two.bytes_served and f_three.bytes_served:
                break
            await asyncio.sleep(0.02)
        assert f_two.bytes_served == len(b"two-data")
        assert f_three.bytes_served == len(b"three-data")
        # the credit was spent on THIS link, but a different bundle link has its own, unspent one
        other_link, other_token = await files.create_bundle_link([one.id, two.id], created_by=7, max_downloads=1)
        other = await client.get(f"/d/{other_token}/raw?i=0")
        assert other.status == 200
        assert link.id != other_link.id
        # ...and this link's own credit really is spent: a 4th distinct item would now be refused
        # (simulated here by revisiting item 0 after the in-memory bundle grant is cleared)
        web_app = client.app[FILES_WEB]
        web_app.bundle_grant.pop((link.id, "test-client"), None)
        exhausted = await client.get(f"/d/{token}/raw?i=0")
        assert exhausted.status == 410
    finally:
        await client.close()
        await svc.store.close()


async def test_forced_join_moves_web_links_to_telegram(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    svc.usernames[101] = "a_bot"
    files = svc.for_tenant(101)
    record = await store_blob(svc, 101, DATA)
    _link, token = await files.create_link(record.id, created_by=7)
    await files.add_required_channel(chat_id=-1001, title="News", invite_url="https://t.me/news", actor="o")
    try:
        assert "t.me/a_bot?start=" in await (await client.get(f"/d/{token}")).text()
        assert (await client.get(f"/d/{token}/raw", allow_redirects=False)).status == 303
    finally:
        await client.close()
        await svc.store.close()


async def test_report_form_shows_the_file_name(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA, name="report-me.pdf")
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7)
    try:
        page = await client.get(f"/d/{token}/report")
        assert page.status == 200
        body = await page.text()
        assert "report-me.pdf" in body
        assert "دلیل گزارش" in body
    finally:
        await client.close()
        await svc.store.close()


async def test_submitting_a_report_notifies_the_bot_owner(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    notified: list[tuple[int, str]] = []

    async def notify_tenant(tenant_id: int, text: str) -> None:
        notified.append((tenant_id, text))

    svc.hooks.notify_tenant = notify_tenant
    file = await store_blob(svc, 101, DATA, name="report-me.pdf")
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7)
    try:
        resp = await client.post(f"/d/{token}/report", data={"reason": "spam", "detail": "looks fake"},
                                 allow_redirects=False)
        assert resp.status == 303 and "sent=1" in resp.headers["Location"]
        assert len(notified) == 1 and notified[0][0] == 101
        assert "report-me.pdf" in notified[0][1]

        pending = await svc.store.list_pending_reports()
        assert len(pending) == 1
        assert pending[0].reason == "spam" and pending[0].detail == "looks fake"
        assert pending[0].file_id == file.id and pending[0].tenant_id == 101
    finally:
        await client.close()
        await svc.store.close()


async def test_an_invalid_reason_is_rejected(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA, name="f.pdf")
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7)
    try:
        resp = await client.post(f"/d/{token}/report", data={"reason": "not-a-real-reason"},
                                 allow_redirects=False)
        assert resp.status == 303 and "sent=1" not in resp.headers["Location"]
        assert await svc.store.list_pending_reports() == []
    finally:
        await client.close()
        await svc.store.close()


async def test_report_submissions_for_one_link_are_rate_limited(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA, name="f.pdf")
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7)
    try:
        for _ in range(5):
            await client.post(f"/d/{token}/report", data={"reason": "spam"}, allow_redirects=False)
        sixth = await client.post(f"/d/{token}/report", data={"reason": "spam"}, allow_redirects=False)
        assert sixth.status == 429
    finally:
        await client.close()
        await svc.store.close()


async def test_an_admin_can_see_and_resolve_a_pending_report(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 101, DATA, name="offending.pdf")
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7)
    try:
        await client.post(f"/d/{token}/report", data={"reason": "malware"}, allow_redirects=False)
        csrf = await login(svc, client, user_id=7, tenant_id=101)

        page = await client.get("/panel/reports?tenant=101")
        assert page.status == 200
        body = await page.text()
        assert "offending.pdf" in body

        pending = await svc.store.list_pending_reports()
        report_id = pending[0].id
        resolve = await client.post("/panel/reports/resolve",
                                    data={"csrf": csrf, "tenant": "101", "report": str(report_id),
                                          "action": "resolve"},
                                    allow_redirects=False)
        assert resolve.status == 303
        assert await svc.store.list_pending_reports() == []
        resolved = await svc.store.get_report(report_id)
        assert resolved is not None and resolved.status == "resolved" and resolved.resolved_by == 7
    finally:
        await client.close()
        await svc.store.close()


async def test_a_child_owner_cannot_resolve_another_tenants_report(tmp_path: Path) -> None:
    svc, client, _ = await client_for(tmp_path)
    file = await store_blob(svc, 202, DATA, name="other-tenant.pdf")
    _link, token = await svc.for_tenant(202).create_link(file.id, created_by=9)
    try:
        await client.post(f"/d/{token}/report", data={"reason": "spam"}, allow_redirects=False)
        csrf = await login(svc, client, user_id=7, tenant_id=101)  # owner of a DIFFERENT bot
        pending = await svc.store.list_pending_reports()
        report_id = pending[0].id
        resolve = await client.post("/panel/reports/resolve",
                                    data={"csrf": csrf, "tenant": "101", "report": str(report_id),
                                          "action": "resolve"},
                                    allow_redirects=False)
        assert resolve.status == 303
        # The report must still be pending: a child owner's own tenant_id=101 cannot touch a
        # report that belongs to tenant 202.
        still_pending = await svc.store.get_report(report_id)
        assert still_pending is not None and still_pending.status == "pending"
    finally:
        await client.close()
        await svc.store.close()
