"""Per-file and per-user ceilings from a plan: combined with the tenant's own setting, never a
fallback that silently replaces "owner left it blank" (see migrations.py v6 and store.tightest_cap)."""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from zikomedia.ingest import IngestError, extract  # noqa: E402
from zikomedia.store import tightest_cap  # noqa: E402
from files_helpers import FakeBot, document_message, make_service  # noqa: E402


def test_tightest_cap_combines_zero_as_unlimited() -> None:
    assert tightest_cap(0, 0) == 0
    assert tightest_cap(100, 0) == 100
    assert tightest_cap(0, 500) == 500
    assert tightest_cap(1000, 500) == 500  # the plan's ceiling is tighter
    assert tightest_cap(100, 500) == 100  # the tenant's own setting is tighter
    assert tightest_cap(0, 0, 0) == 0
    assert tightest_cap(50, 10, 30) == 10


async def test_a_plan_ceiling_applies_when_the_owner_never_set_one(tmp_path: Path) -> None:
    """The owner's own tenant_settings.max_file_mb is NULL (never touched) -- exactly the common
    case, since the panel form writes NULL whenever that field is left blank."""
    svc = await make_service(tmp_path)
    files = svc.for_tenant(5)
    plan = await svc.store.create_plan(name="Gold", max_file_mb=1, price_toman=1, duration_days=0,
                                       actor="admin:1")  # 1 MB, deliberately tiny and easy to trip
    receipt = await files.submit_receipt(requested_by=7, plan_id=plan.id, amount_toman=1,
                                         photo_file_id="p1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)

    bot = FakeBot({"f1": b"x"})
    with pytest.raises(IngestError) as caught:
        await svc.ingestor.ingest(bot, files, extract(document_message("f1", "U", 2 * 1024 * 1024)),
                                  uploader_id=9)
    assert caught.value.code == "too_large" and caught.value.info["limit_mb"] == 1
    await svc.store.close()


async def test_the_owners_own_tighter_setting_still_wins_over_a_looser_plan(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(5)
    plan = await svc.store.create_plan(name="Gold", max_file_mb=500, price_toman=1, duration_days=0,
                                       actor="admin:1")
    receipt = await files.submit_receipt(requested_by=7, plan_id=plan.id, amount_toman=1,
                                         photo_file_id="p1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    await files.update_settings("owner:7", max_file_mb=1)  # the owner's own, tighter cap

    bot = FakeBot({"f1": b"x"})
    with pytest.raises(IngestError) as caught:
        await svc.ingestor.ingest(bot, files, extract(document_message("f1", "U", 2 * 1024 * 1024)),
                                  uploader_id=9)
    assert caught.value.info["limit_mb"] == 1  # the tenant's own 1 MB, not the plan's looser 500
    await svc.store.close()


async def test_no_plan_and_no_owner_setting_stays_unlimited(tmp_path: Path) -> None:
    """Regression guard: a tenant that never had a plan and never touched max_file_mb must see
    EXACTLY the same (unlimited) state as before plans existed."""
    svc = await make_service(tmp_path)
    settings = await svc.for_tenant(5).settings()
    assert settings.max_file_mb == 0 and settings.plan_max_file_mb == 0  # both "no cap"
    await svc.store.close()


async def test_deactivating_a_plan_keeps_its_ceiling_in_effect(tmp_path: Path) -> None:
    """Unlike quota_mb/default_expiry_days, a plan's max_file_mb/per_user_quota_mb IS retroactive
    on deactivation -- it is a feature limit of the plan's terms, not something paid for and
    owed, so an admin's set_plan_limits (and deactivation keeping the existing ceiling) applying
    immediately is intentional, unlike set_plan_active for quota_mb."""
    svc = await make_service(tmp_path)
    files = svc.for_tenant(5)
    plan = await svc.store.create_plan(name="Gold", max_file_mb=1, price_toman=1, duration_days=0,
                                       actor="admin:1")
    receipt = await files.submit_receipt(requested_by=7, plan_id=plan.id, amount_toman=1,
                                         photo_file_id="p1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    await svc.store.set_plan_active(plan.id, False, actor="admin:1")
    settings = await files.settings()
    assert settings.plan_max_file_mb == 1  # still enforced after deactivation
    await svc.store.close()


async def test_set_plan_limits_updates_and_validates(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", price_toman=1, duration_days=0, actor="admin:1")
    updated = await svc.store.set_plan_limits(plan.id, max_file_mb=250, per_user_quota_mb=10,
                                              actor="admin:1")
    assert updated is not None and updated.max_file_mb == 250 and updated.per_user_quota_mb == 10
    with pytest.raises(ValueError):
        await svc.store.set_plan_limits(plan.id, max_file_mb=-1, per_user_quota_mb=0, actor="admin:1")
    assert await svc.store.set_plan_limits(999_999, max_file_mb=1, per_user_quota_mb=1,
                                           actor="admin:1") is None
    await svc.store.close()


async def test_per_user_quota_ceiling_applies_in_everyone_bots(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(5)
    await files.update_settings("admin:1", upload_policy="everyone")
    plan = await svc.store.create_plan(name="Gold", per_user_quota_mb=1, price_toman=1,
                                       duration_days=0, actor="admin:1")
    receipt = await files.submit_receipt(requested_by=7, plan_id=plan.id, amount_toman=1,
                                         photo_file_id="p1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)

    bot = FakeBot({"f1": b"x" * (2 * 1024 * 1024)})
    # A non-owner uploader (is_owner=False) is subject to the per-user ceiling; an owner is exempt.
    result = await svc.ingestor.ingest(
        bot, files, extract(document_message("f1", "U", 2 * 1024 * 1024)), uploader_id=8, is_owner=False)
    assert not result.file.web_downloadable  # over the 1 MB per-user cap: kept in Telegram only
    await svc.store.close()


async def test_an_owner_is_exempt_from_the_per_user_plan_ceiling(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(5)
    plan = await svc.store.create_plan(name="Gold", per_user_quota_mb=1, price_toman=1,
                                       duration_days=0, actor="admin:1")
    receipt = await files.submit_receipt(requested_by=7, plan_id=plan.id, amount_toman=1,
                                         photo_file_id="p1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)

    bot = FakeBot({"f1": b"x" * (2 * 1024 * 1024)})
    result = await svc.ingestor.ingest(
        bot, files, extract(document_message("f1", "U", 2 * 1024 * 1024)), uploader_id=7, is_owner=True)
    assert result.file.web_downloadable  # the owner's own upload ignores the per-user cap
    await svc.store.close()
