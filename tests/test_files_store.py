"""ZIKO Media metadata store: migrations, tenant isolation, links, limits, expiry, deletion."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from zikomedia.migrations import LATEST, MASTER_SCOPE  # noqa: E402
from zikomedia.store import FileStore, NotFound, token_hash, verify_password  # noqa: E402
from files_helpers import Clock, make_service, store_blob  # noqa: E402


async def test_migrations_are_versioned_and_idempotent(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "files.sqlite3")
    await store.initialize()
    assert await store.schema_version() == LATEST
    assert await store.migrate() == LATEST  # second run changes nothing
    await store.close()
    reopened = FileStore(tmp_path / "files.sqlite3")
    await reopened.initialize()
    assert await reopened.schema_version() == LATEST
    await reopened.close()


async def test_newer_schema_is_refused(tmp_path: Path) -> None:
    import sqlite3
    path = tmp_path / "files.sqlite3"
    sqlite3.connect(path).execute(f"PRAGMA user_version={LATEST + 1}")
    store = FileStore(path)
    with pytest.raises(Exception, match="newer than this release"):
        await store.initialize()
    await store.close()


async def test_tenants_cannot_see_or_change_each_others_files(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    a, b = svc.for_tenant(101), svc.for_tenant(202)
    file = await store_blob(svc, 101, b"secret of a", unique="U1")
    link, _token = await a.create_link(file.id, created_by=7)

    assert await b.get_file(file.id) is None
    assert (await b.list_files(status="all"))[1] == 0
    assert await b.delete_files([file.id], actor="t") == []
    assert await b.revoke_link(link.id, actor="t") is False
    assert await b.get_link(link.id) is None
    assert await b.reusable_blob("U1") is None
    assert await b.set_file_expiry(file.id, None, actor="t") is False
    with pytest.raises(NotFound):
        await b.create_link(file.id, created_by=1)
    assert (await b.usage())["stored"] == 0
    assert await a.get_file(file.id) is not None  # untouched
    await svc.store.close()


async def test_tenant_id_cannot_be_smuggled_into_settings(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    with pytest.raises(ValueError):
        await svc.for_tenant(101).update_settings("x", tenant_id=202)
    with pytest.raises(ValueError):
        svc.for_tenant(-1)
    await svc.store.close()


async def test_link_tokens_are_random_and_stored_only_as_hash(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    file = await store_blob(svc, 101, b"x")
    tokens = {(await svc.for_tenant(101).create_link(file.id, created_by=7))[1] for _ in range(20)}
    assert len(tokens) == 20 and all(len(t) >= 32 for t in tokens)
    import sqlite3
    dump = "\n".join(sqlite3.connect(svc.config.db_path).iterdump())
    assert not any(t in dump for t in tokens)
    assert all(token_hash(t) in dump for t in tokens)
    await svc.store.close()


async def test_password_links_hash_with_scrypt(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    file = await store_blob(svc, 101, b"x")
    _link, token = await svc.for_tenant(101).create_link(file.id, created_by=7, password="pass1234")
    view = await svc.store.resolve_link(token)
    assert view.state == "ok" and view.password_hash and view.password_hash.startswith("scrypt2$")
    assert verify_password("pass1234", view.password_hash)
    assert not verify_password("wrong", view.password_hash)
    with pytest.raises(ValueError):
        await svc.for_tenant(101).create_link(file.id, created_by=7, password="abc")
    await svc.store.close()


def test_legacy_scrypt_hashes_still_verify() -> None:
    """Passwords hashed before the cost upgrade (format "scrypt$salt$hash") must keep working."""
    import base64
    import hashlib
    salt = b"0" * 16
    digest = hashlib.scrypt(b"old-password", salt=salt, n=2**14, r=8, p=1, dklen=32)
    legacy = "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()
    assert verify_password("old-password", legacy)
    assert not verify_password("wrong", legacy)
    assert not verify_password("old-password", "not$a$valid$hash$at$all")
    assert not verify_password("old-password", "scrypt2$garbage$values$here$x$y")


async def test_download_limit_is_atomic(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    file = await store_blob(svc, 101, b"x")
    link, token = await svc.for_tenant(101).create_link(file.id, created_by=7, max_downloads=2)
    import asyncio
    results = await asyncio.gather(*(svc.store.start_download(link.id) for _ in range(10)))
    assert results.count(True) == 2
    assert (await svc.store.resolve_link(token)).state == "exhausted"
    await svc.store.close()


async def test_expiry_of_links_and_files(tmp_path: Path) -> None:
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    files = svc.for_tenant(101)
    file = await store_blob(svc, 101, b"x", expires_at=files.expiry_for(await files.settings(), 2))
    link, token = await files.create_link(file.id, created_by=7, expires_days=30)
    assert link.expires_at == file.expires_at  # a link never outlives its file
    _short, short_token = await files.create_link(file.id, created_by=7, expires_days=1)
    clock.now += timedelta(days=1, minutes=1)
    assert (await svc.store.resolve_link(short_token)).state == "expired"
    assert (await svc.store.resolve_link(token)).state == "ok"
    clock.now += timedelta(days=1)
    assert (await svc.store.resolve_link(token)).state == "expired"
    released = await svc.store.expire_due()
    assert released and (await files.get_file(file.id)) is None
    assert (await svc.store.resolve_link(token)).state in {"deleted", "expired"}
    await svc.store.close()


async def test_deduplication_and_reference_counted_deletion(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    first = await store_blob(svc, 101, b"same bytes", name="one")
    second = await store_blob(svc, 101, b"same bytes", name="two")
    assert first.storage_key == second.storage_key
    assert (await files.usage())["stored"] == len(b"same bytes")  # stored once
    await svc.delete_files(files, [first.id], actor="t")
    assert svc.backend.exists(second.storage_key)  # still used by "two"
    await svc.delete_files(files, [second.id], actor="t")
    assert not svc.backend.exists(second.storage_key)
    deleted, total = await files.list_files(status="deleted")
    assert total == 2 and {f.name for f in deleted} == {"one", "two"}
    await svc.store.close()


async def test_bulk_delete_revokes_links(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    records = [await store_blob(svc, 101, bytes([i]) * 10) for i in range(5)]
    tokens = [(await files.create_link(r.id, created_by=7))[1] for r in records]
    await svc.delete_files(files, [r.id for r in records[:3]], actor="owner:7")
    states = [(await svc.store.resolve_link(t)).state for t in tokens]
    assert states[:3] == ["deleted"] * 3 and states[3:] == ["ok"] * 2
    assert [a["action"] for a in await files.audit_log()].count("file.delete") == 3
    await svc.store.close()


async def test_search_escapes_wildcards(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    await store_blob(svc, 101, b"1", name="report_2026.pdf")
    await store_blob(svc, 101, b"2", name="reportX2026.pdf")
    found, total = await svc.for_tenant(101).list_files(query="report_")
    assert total == 1 and found[0].name == "report_2026.pdf"
    await svc.store.close()


async def test_login_tokens_are_single_use_and_scoped(tmp_path: Path) -> None:
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    url = await svc.issue_login_url(user_id=7, tenant_id=101)
    token = url.split("t=", 1)[1]
    sid, session = await svc.store.consume_login_token(token, client="c")
    assert session.scope == 101 and not session.is_master
    assert await svc.store.consume_login_token(token, client="c") is None
    assert (await svc.store.get_session(sid)).user_id == 7
    admin = (await svc.issue_login_url(user_id=1, tenant_id=0)).split("t=", 1)[1]
    assert (await svc.store.consume_login_token(admin, client="c"))[1].scope == MASTER_SCOPE
    # a non-admin on the master bot only gets the master bot's own tenant
    other = (await svc.issue_login_url(user_id=5, tenant_id=0)).split("t=", 1)[1]
    assert (await svc.store.consume_login_token(other, client="c"))[1].scope == 0
    late = (await svc.issue_login_url(user_id=7, tenant_id=101)).split("t=", 1)[1]
    clock.now += timedelta(minutes=11)
    assert await svc.store.consume_login_token(late, client="c") is None
    await svc.store.close()


async def test_bans_are_per_tenant(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    await svc.for_tenant(101).set_banned(55, True, actor="owner:7")
    assert await svc.for_tenant(101).touch_user(55) is False
    assert await svc.for_tenant(202).touch_user(55) is True
    await svc.store.close()


async def test_reaction_toggles_off_and_switches(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    record = await store_blob(svc, 101, b"x")
    assert await files.set_reaction(record.id, 1, "like") == (1, 0)
    assert await files.set_reaction(record.id, 2, "dislike") == (1, 1)
    assert await files.set_reaction(record.id, 1, "like") == (0, 1)  # same reaction again: cleared
    assert await files.set_reaction(record.id, 2, "like") == (1, 0)  # switched from dislike to like
    await svc.store.close()


async def test_reactions_are_isolated_per_tenant(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    a, b = svc.for_tenant(101), svc.for_tenant(202)
    record = await store_blob(svc, 101, b"x")
    await a.set_reaction(record.id, 1, "like")
    assert await a.reaction_counts(record.id) == (1, 0)
    assert await b.reaction_counts(record.id) == (0, 0)  # another tenant never sees it
    with pytest.raises(ValueError):
        await a.set_reaction(record.id, 1, "neutral")
    await svc.store.close()


async def test_deleting_a_file_clears_its_reactions(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    record = await store_blob(svc, 101, b"x")
    await files.set_reaction(record.id, 1, "like")
    await files.set_reaction(record.id, 2, "dislike")
    await files.delete_files([record.id], actor="owner:7")
    assert await files.reaction_counts(record.id) == (0, 0)
    await svc.store.close()
