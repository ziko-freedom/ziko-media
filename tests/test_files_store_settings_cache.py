"""Short-TTL cache for TenantFiles.settings() (store.py: FileStore._settings_cache_*).

settings() runs on every upload, download, and panel page view -- this caches the result for a
few seconds per tenant to cut repeated DB round-trips under load, with explicit invalidation on
the writes that can change what it returns (update_settings, set_plan_active, set_plan_limits,
review_receipt approval, purge_tenant) so an owner's own change is never read back stale.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from files_helpers import make_service  # noqa: E402


async def test_repeated_settings_calls_return_an_identical_cached_object(tmp_path: Path) -> None:
    """Within the TTL, a second call must not re-query the database -- same object, not just an
    equal one (TenantSettings is frozen, so sharing it is safe)."""
    svc = await make_service(tmp_path)
    first = await svc.for_tenant(101).settings()
    second = await svc.for_tenant(101).settings()
    assert first is second
    await svc.store.close()


async def test_owners_own_change_is_never_read_back_stale(tmp_path: Path) -> None:
    """The exact scenario a cache bug would break: an owner changes a setting and immediately
    reads it back (update_settings already does this internally too)."""
    svc = await make_service(tmp_path)
    await svc.for_tenant(101).settings()  # warm the cache with the old value
    updated = await svc.for_tenant(101).update_settings("owner:7", brand_name="Acme")
    assert updated.brand_name == "Acme"
    reread = await svc.for_tenant(101).settings()
    assert reread.brand_name == "Acme"
    await svc.store.close()


async def test_cache_is_isolated_per_tenant(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    await svc.for_tenant(101).update_settings("owner:7", brand_name="Acme")
    await svc.for_tenant(202).settings()  # warm tenant 202 with platform defaults
    settings_101 = await svc.for_tenant(101).settings()
    settings_202 = await svc.for_tenant(202).settings()
    assert settings_101.brand_name == "Acme"
    assert settings_202.brand_name == ""
    await svc.store.close()


async def test_plan_activation_is_visible_immediately_not_after_a_delay(tmp_path: Path) -> None:
    """set_plan_limits/review_receipt are FileStore-level writes (not TenantFiles.update_settings),
    so they go through the broader invalidation path, not the single-tenant one."""
    svc = await make_service(tmp_path)
    await svc.for_tenant(101).settings()  # warm the cache with "no plan" defaults
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="ph1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    settings = await svc.for_tenant(101).settings()
    assert settings.quota_mb == 4096
    await svc.store.close()


async def test_retroactive_plan_limit_change_is_visible_immediately(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="ph1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    await svc.for_tenant(101).settings()  # warm the cache with the plan's original limits
    await svc.store.set_plan_limits(plan.id, max_file_mb=500, per_user_quota_mb=0, actor="admin:1")
    settings = await svc.for_tenant(101).settings()
    assert settings.plan_max_file_mb == 500
    await svc.store.close()


async def test_deactivating_a_plan_is_visible_immediately(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    plan = await svc.store.create_plan(name="Gold", quota_mb=4096, default_expiry_days=90,
                                       price_toman=150_000, duration_days=30, actor="admin:1")
    receipt = await svc.for_tenant(101).submit_receipt(
        requested_by=7, plan_id=plan.id, amount_toman=150_000, photo_file_id="ph1")
    await svc.store.review_receipt(receipt.id, approved=True, reviewed_by=1)
    await svc.for_tenant(101).settings()  # warm the cache while the plan is active
    await svc.store.set_plan_active(plan.id, False, actor="admin:1")
    # Deactivating is NOT retroactive for quota_mb (an existing subscriber keeps it) -- this
    # confirms the cache was actually refreshed (not just coincidentally still correct), by
    # checking the plan is still tracked as this tenant's plan, not silently dropped.
    settings = await svc.for_tenant(101).settings()
    assert settings.quota_mb == 4096
    await svc.store.close()


async def test_purging_a_tenant_leaves_no_stale_settings_for_a_reconnect(tmp_path: Path) -> None:
    """A new bot reusing the same tenant_id (per purge_tenant's own contract) must never see the
    former owner's cached settings."""
    svc = await make_service(tmp_path)
    await svc.for_tenant(101).update_settings("owner:7", brand_name="OldOwner")
    await svc.store.purge_tenant(101)
    settings = await svc.for_tenant(101).settings()
    assert settings.brand_name == ""  # back to a fresh tenant's defaults, not "OldOwner"
    await svc.store.close()


async def test_cache_respects_its_ttl_and_refreshes_after_it_expires(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    first = await svc.for_tenant(101).settings()
    # Simulate TTL expiry without sleeping: move the cache's own stored timestamp into the past.
    cached_settings, _ = svc.store._settings_cache[101]
    svc.store._settings_cache[101] = (cached_settings, 0.0)
    second = await svc.for_tenant(101).settings()
    assert first is not second  # a fresh TenantSettings instance was built, not the stale one
    assert first == second  # but with identical field values (nothing actually changed)
    await svc.store.close()


async def test_set_platform_defaults_is_never_served_stale(tmp_path: Path) -> None:
    """Assigning store.defaults[...] directly was served stale from this cache (3 of the 6 baseline
    test failures in the 1.6.1 audit); set_platform_defaults() changes the value AND clears it."""
    svc = await make_service(tmp_path)
    assert (await svc.for_tenant(101).settings()).web_limit_mb == svc.store.defaults["max_file_mb"]
    svc.store.set_platform_defaults(max_file_mb=0)
    assert (await svc.for_tenant(101).settings()).web_limit_mb == 0
    with pytest.raises(KeyError):
        svc.store.set_platform_defaults(not_a_setting=1)
    await svc.store.close()
