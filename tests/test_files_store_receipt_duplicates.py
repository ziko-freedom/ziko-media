"""Duplicate payment-receipt photo detection (store.py: FileStore.find_receipts_by_photo,
migration 10's photo_unique_id column, and migration 12's photo_sha256 content-hash column) --
flags a reviewing admin that the same photo was submitted before, anywhere on the platform,
without ever blocking or rejecting a submission by itself (a legitimate resubmission, e.g. after
an earlier rejection, must still go through).
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from files_helpers import make_service  # noqa: E402


async def test_a_photo_submitted_once_has_no_duplicates(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-a",
        photo_unique_id="UNIQ-A")
    duplicates = await svc.store.find_receipts_by_photo(receipt.photo_unique_id, exclude_id=receipt.id)
    assert duplicates == []
    await svc.store.close()


async def test_the_same_photo_reused_across_different_tenants_is_flagged(tmp_path: Path) -> None:
    """The exact abuse case this feature exists for: a single real payment receipt submitted to
    more than one child bot (tenant), hoping each reviews it independently."""
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    first = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-a",
        photo_unique_id="UNIQ-SHARED")
    second = await svc.for_tenant(202).submit_receipt(
        requested_by=8, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-b",
        photo_unique_id="UNIQ-SHARED")  # same underlying photo, different tenant and file_id
    duplicates = await svc.store.find_receipts_by_photo(second.photo_unique_id, exclude_id=second.id)
    assert len(duplicates) == 1 and duplicates[0].id == first.id
    await svc.store.close()


async def test_receipts_with_no_photo_unique_id_are_never_compared(tmp_path: Path) -> None:
    """Receipts from before this column existed (or any caller that omits it) have NULL --
    find_receipts_by_photo must treat that as "nothing to compare", never a false match."""
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-a")
    assert receipt.photo_unique_id is None
    assert await svc.store.find_receipts_by_photo(receipt.photo_unique_id, exclude_id=receipt.id) == []
    await svc.store.close()


async def test_a_rejected_receipts_photo_being_reused_is_still_flagged(tmp_path: Path) -> None:
    """Status is not a filter here: a rejected receipt's photo reused somewhere else is exactly
    as suspicious as an approved one's -- reviewing admins decide, this never pre-filters."""
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    first = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-a",
        photo_unique_id="UNIQ-REUSED")
    await svc.store.review_receipt(first.id, approved=False, reviewed_by=1)
    second = await svc.for_tenant(202).submit_receipt(
        requested_by=8, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-b",
        photo_unique_id="UNIQ-REUSED")
    duplicates = await svc.store.find_receipts_by_photo(second.photo_unique_id, exclude_id=second.id)
    assert len(duplicates) == 1 and duplicates[0].status == "rejected"
    await svc.store.close()


async def test_exclude_id_never_reports_a_receipt_as_its_own_duplicate(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-a",
        photo_unique_id="UNIQ-SELF")
    duplicates = await svc.store.find_receipts_by_photo(receipt.photo_unique_id, exclude_id=receipt.id)
    assert receipt.id not in [d.id for d in duplicates]
    await svc.store.close()


async def test_different_photos_are_never_flagged_as_duplicates(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    a = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-a",
        photo_unique_id="UNIQ-A")
    b = await svc.for_tenant(202).submit_receipt(
        requested_by=8, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-b",
        photo_unique_id="UNIQ-B")
    assert await svc.store.find_receipts_by_photo(a.photo_unique_id, exclude_id=a.id) == []
    assert await svc.store.find_receipts_by_photo(b.photo_unique_id, exclude_id=b.id) == []
    await svc.store.close()


async def test_content_hash_catches_a_reupload_that_file_unique_id_alone_would_miss(tmp_path: Path) -> None:
    """Regression for finding #6 of the 1.6.0 review: file_unique_id is stable only for the SAME
    Telegram message/file; re-uploading the identical image (a fresh send, a screenshot of it)
    gets a brand new file_unique_id, so the old single-key check would report no duplicate at
    all. photo_sha256 (migration 12) catches it because the underlying bytes did not change."""
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    first = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-a",
        photo_unique_id="UNIQ-A", photo_sha256="hash-shared")
    second = await svc.for_tenant(202).submit_receipt(
        requested_by=8, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-b",
        photo_unique_id="UNIQ-B",  # a DIFFERENT file_unique_id -- re-uploaded, not re-sent
        photo_sha256="hash-shared")  # but the same underlying image bytes
    by_unique_id_only = await svc.store.find_receipts_by_photo(second.photo_unique_id, exclude_id=second.id)
    assert by_unique_id_only == []  # the old single-key check would have missed this entirely
    by_both = await svc.store.find_receipts_by_photo(second.photo_unique_id,
                                                      photo_sha256=second.photo_sha256, exclude_id=second.id)
    assert len(by_both) == 1 and by_both[0].id == first.id
    await svc.store.close()


async def test_receipts_with_no_photo_sha256_are_never_falsely_matched(tmp_path: Path) -> None:
    """A caller that could not download/hash the photo (network failure, outsized file) passes
    None -- this must behave exactly like an old pre-migration-12 receipt: nothing to compare,
    never a false positive against another NULL."""
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    a = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-a", photo_unique_id="UNIQ-X")
    b = await svc.for_tenant(202).submit_receipt(
        requested_by=8, plan_id=plan.id, amount_toman=150_000, photo_file_id="fid-b", photo_unique_id="UNIQ-Y")
    assert a.photo_sha256 is None and b.photo_sha256 is None
    assert await svc.store.find_receipts_by_photo(a.photo_unique_id, photo_sha256=a.photo_sha256,
                                                  exclude_id=a.id) == []
    await svc.store.close()
