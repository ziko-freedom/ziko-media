"""Indexed substring search over file names (migrations.py v7, FTS5 trigram tokenizer).

Replaces the old `LIKE '%...%'` full per-tenant scan for terms of 3+ characters; shorter terms
keep using LIKE because the trigram tokenizer itself has no matches below that length. Both paths
must produce IDENTICAL results to the pre-FTS5 behaviour -- this file is mostly a regression
guard for that, not just a "does FTS5 work" smoke test.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from zikomedia.store import FileStore, _fts_phrase  # noqa: E402
from files_helpers import make_service, store_blob  # noqa: E402


def test_fts_phrase_escapes_embedded_quotes_and_leaves_operators_literal() -> None:
    assert _fts_phrase("report_2026") == '"report_2026"'
    assert _fts_phrase('a"b') == '"a""b"'
    assert _fts_phrase("AND OR NOT *") == '"AND OR NOT *"'  # never interpreted as FTS5 syntax


async def test_search_escapes_wildcards_via_the_indexed_path(tmp_path: Path) -> None:
    """Same scenario as the original LIKE-based test (store.py's prior behaviour): an underscore
    in the query must match a literal underscore, not the SQL LIKE wildcard meaning -- now
    proven through the trigram index instead of escaped LIKE."""
    svc = await make_service(tmp_path)
    await store_blob(svc, 101, b"1", name="report_2026.pdf")
    await store_blob(svc, 101, b"2", name="reportX2026.pdf")
    found, total = await svc.for_tenant(101).list_files(query="report_")
    assert total == 1 and found[0].name == "report_2026.pdf"
    await svc.store.close()


async def test_short_queries_fall_back_to_like_and_still_match(tmp_path: Path) -> None:
    """A 1-2 character query bypasses the trigram index entirely (it has no matches below 3
    characters) and must still find results via the original LIKE path -- not silently return
    nothing, which would be a real regression for anyone searching a short term."""
    svc = await make_service(tmp_path)
    await store_blob(svc, 101, b"1", name="cat.pdf")
    await store_blob(svc, 101, b"2", name="dog.pdf")
    found, total = await svc.for_tenant(101).list_files(query="c")
    assert total == 1 and found[0].name == "cat.pdf"
    found2, total2 = await svc.for_tenant(101).list_files(query="ca")
    assert total2 == 1 and found2[0].name == "cat.pdf"
    await svc.store.close()


async def test_search_is_scoped_to_the_tenant(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    await store_blob(svc, 101, b"1", name="shared_report.pdf", unique="A")
    await store_blob(svc, 202, b"2", name="shared_report.pdf", unique="B")
    found, total = await svc.for_tenant(101).list_files(query="shared_report")
    assert total == 1 and found[0].tenant_id == 101
    await svc.store.close()


async def test_search_matches_persian_filenames(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    await store_blob(svc, 101, b"1", name="گزارش_مالی.pdf")
    await store_blob(svc, 101, b"2", name="یادداشت.txt")
    found, total = await svc.for_tenant(101).list_files(query="گزارش")
    assert total == 1 and found[0].name == "گزارش_مالی.pdf"
    await svc.store.close()


async def test_a_query_containing_fts5_operator_syntax_is_treated_as_literal_text(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    await store_blob(svc, 101, b"1", name="AND OR NOT weird*name.txt")
    found, total = await svc.for_tenant(101).list_files(query="AND OR")
    assert total == 1 and "AND OR" in found[0].name
    await svc.store.close()


async def test_deleting_a_file_removes_it_from_the_search_index(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    record = await store_blob(svc, 101, b"1", name="temporary_file.pdf")
    _found, total = await svc.for_tenant(101).list_files(query="temporary_file")
    assert total == 1
    await svc.for_tenant(101).delete_files([record.id], actor="t")
    _found2, total2 = await svc.for_tenant(101).list_files(query="temporary_file", status="active")
    assert total2 == 0
    # The soft-deleted row is still searchable under status="deleted" -- the FTS index is not the
    # thing enforcing visibility, the same deleted_at filter the old LIKE-based query always used.
    found3, total3 = await svc.for_tenant(101).list_files(query="temporary_file", status="deleted")
    assert total3 == 1 and found3[0].id == record.id
    await svc.store.close()


async def test_pre_existing_rows_are_searchable_after_upgrading_from_an_older_schema(tmp_path: Path) -> None:
    """A real upgrade: a database already at schema v6 (no files_fts yet) with existing rows must
    have them backfilled into the index by migration v7, not just newly-inserted rows."""
    import aiosqlite

    from zikomedia.migrations import LATEST, MIGRATIONS
    path = tmp_path / "files.sqlite3"
    conn = await aiosqlite.connect(str(path))
    for version, sql in MIGRATIONS[:6]:  # stop right before the FTS5 migration
        await conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={version};\nCOMMIT;")
    await conn.execute(
        "INSERT INTO files (tenant_id, uploader_id, blob_id, name, mime, kind, size, created_at) "
        "VALUES (101, 7, 0, 'legacy_report.pdf', 'application/pdf', 'document', 10, '2026-01-01T00:00:00Z')")
    await conn.commit()
    await conn.close()

    store = FileStore(path)
    await store.initialize()  # runs migration 7, including the backfill
    assert await store.schema_version() == LATEST  # initialize() applies EVERY pending migration
    found, total = await store.for_tenant(101).list_files(query="legacy_report")
    assert total == 1 and found[0].name == "legacy_report.pdf"
    await store.close()
