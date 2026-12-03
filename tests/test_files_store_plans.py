"""Plans and card-to-card payment receipts: admin CRUD, tenant quota, approval/rejection."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from zikomedia.store import NotFound  # noqa: E402
from files_helpers import Clock, make_service  # noqa: E402


async def test_tenant_without_a_plan_uses_platform_defaults(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    settings = await svc.for_tenant(101).settings()
    assert settings.quota_mb == svc.store.defaults["quota_mb"]
    assert await svc.for_tenant(101).current_plan() is None
    await svc.store.close()


async def test_approving_a_receipt_activates_the_plan_quota(tmp_path: Path) -> None:
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="ph1")
    assert receipt.status == "pending"

    result = await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    assert result is not None and result.status == "approved"

    current = await svc.for_tenant(101).current_plan()
    assert current is not None and current[0].id == plan.id
    settings = await svc.for_tenant(101).settings()
    assert settings.quota_mb == 4096 and settings.default_expiry_days == 90
    await svc.store.close()


async def test_an_explicit_tenant_setting_still_wins_over_the_plan(tmp_path: Path) -> None:
    """A plan only replaces the platform *fallback*; an admin's own choice on this one tenant
    (quota_mb set explicitly in tenant_settings) must keep winning, same as it already did
    against the platform default before plans existed."""
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, price_toman=1, duration_days=30,
                                       actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="ph1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    await svc.for_tenant(101).update_settings("admin:1", quota_mb=777)
    assert (await svc.for_tenant(101).settings()).quota_mb == 777
    await svc.store.close()


async def test_plan_expiry_falls_back_to_platform_defaults(tmp_path: Path) -> None:
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, price_toman=1, duration_days=1,
                                       actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="ph1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    assert (await svc.for_tenant(101).settings()).quota_mb == 4096

    clock.now += timedelta(days=1, minutes=1)
    assert await svc.for_tenant(101).current_plan() is None
    assert (await svc.for_tenant(101).settings()).quota_mb == svc.store.defaults["quota_mb"]
    await svc.store.close()


async def test_a_never_expiring_plan_stays_active(tmp_path: Path) -> None:
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, price_toman=1, duration_days=0,
                                       actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="ph1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    clock.now += timedelta(days=3650)
    assert await svc.for_tenant(101).current_plan() is not None
    assert (await svc.for_tenant(101).settings()).quota_mb == 4096
    await svc.store.close()


async def test_deactivating_a_plan_is_not_retroactive(tmp_path: Path) -> None:
    """Deactivating only hides a plan from NEW assignment (list_plans(active_only=True) and
    submit_receipt): a tenant who already paid for it must keep its quota until an admin moves
    them to something else or it naturally expires -- see TenantFiles._effective_defaults."""
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, price_toman=1, duration_days=0,
                                       actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="ph1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    assert (await svc.for_tenant(101).settings()).quota_mb == 4096

    assert await svc.store.set_plan_active(plan.id, False, actor="admin:1") is True
    current = await svc.for_tenant(101).current_plan()
    assert current is not None and current[0].id == plan.id  # still shown to the tenant
    assert (await svc.for_tenant(101).settings()).quota_mb == 4096  # quota untouched

    assert plan.id not in {p.id for p in await svc.store.list_plans(active_only=True)}
    await svc.store.close()


async def test_rejecting_a_receipt_never_activates_a_plan(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", price_toman=1, duration_days=30, actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="ph1")
    result = await svc.store.review_receipt(receipt.id, approved=False, reviewed_by=1)
    assert result is not None and result.status == "rejected"
    assert await svc.for_tenant(101).current_plan() is None
    await svc.store.close()


async def test_a_receipt_cannot_be_reviewed_twice(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", price_toman=1, duration_days=30, actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="ph1")
    first = await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    assert first is not None
    second = await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    assert second is None  # already approved: indistinguishable from "not found"
    await svc.store.close()


async def test_submitting_a_receipt_for_an_inactive_plan_is_refused(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", price_toman=1, duration_days=30, actor="admin:1")
    await svc.store.set_plan_active(plan.id, False, actor="admin:1")
    with pytest.raises(NotFound):
        await svc.for_tenant(101).submit_receipt(
            requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="ph1")
    await svc.store.close()


async def test_tenants_cannot_see_each_others_plan(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, price_toman=1, duration_days=0,
                                       actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="ph1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    assert await svc.for_tenant(101).current_plan() is not None
    assert await svc.for_tenant(202).current_plan() is None  # a different tenant, no plan
    await svc.store.close()


async def test_plan_validation_rejects_bad_input(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    with pytest.raises(ValueError):
        await svc.store.create_plan(name="", price_toman=1, actor="admin:1")
    with pytest.raises(ValueError):
        await svc.store.create_plan(name="x", quota_mb=-1, actor="admin:1")
    await svc.store.close()


async def test_set_plan_active_on_an_unknown_plan_returns_false(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    assert await svc.store.set_plan_active(999_999, True, actor="admin:1") is False
    await svc.store.close()
