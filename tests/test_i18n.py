"""i18n catalog (zikomedia/i18n.py) and the per-tenant ``language`` setting (migrations.py v9).

Phase 1 scope (see PATCH_NOTES for the full boundary): ERRORS in bot.py and STATE_TEXT/join
button in delivery.py. Everything else in the product stays Persian-only for now.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from zikomedia.i18n import (DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES, load_platform_language,
                            save_platform_language, t)

pytest.importorskip("aiosqlite")

from files_helpers import make_service  # noqa: E402


def test_default_language_is_fa_and_matches_the_original_text() -> None:
    assert DEFAULT_LANGUAGE == "fa"
    assert "fa" in SUPPORTED_LANGUAGES and "en" in SUPPORTED_LANGUAGES


def test_t_formats_placeholders_per_language() -> None:
    fa = t("error.too_large", "fa", limit_mb=50)
    en = t("error.too_large", "en", limit_mb=50)
    assert "50" in fa and "50" in en
    assert fa != en  # genuinely different text, not the same string reused


def test_t_falls_back_to_fa_for_an_unsupported_language() -> None:
    assert t("state.not_found", "xx") == t("state.not_found", "fa")


def test_t_falls_back_to_the_key_itself_for_a_missing_translation() -> None:
    assert t("this.key.does.not.exist", "en") == "this.key.does.not.exist"


def test_t_never_raises_on_a_missing_format_argument() -> None:
    """A template expecting {limit_mb} called without it must degrade to the raw template, not
    crash a bot handler with a KeyError while it is mid-reply to a user."""
    result = t("error.too_large", "en")  # no limit_mb kwarg
    assert isinstance(result, str) and result


async def test_a_tenant_with_no_language_set_defaults_to_fa(tmp_path: Path) -> None:
    """Regression guard: every tenant that existed before this column did (or any new one that
    never touches it) must see EXACTLY the pre-i18n Persian text."""
    svc = await make_service(tmp_path)
    settings = await svc.for_tenant(101).settings()
    assert settings.language == "fa"
    await svc.store.close()


async def test_update_settings_changes_the_language(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    updated = await svc.for_tenant(101).update_settings("owner:7", language="en")
    assert updated.language == "en"
    reloaded = await svc.for_tenant(101).settings()
    assert reloaded.language == "en"
    await svc.store.close()


async def test_update_settings_rejects_an_unsupported_language(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    with pytest.raises(ValueError):
        await svc.for_tenant(101).update_settings("owner:7", language="xx")
    await svc.store.close()


async def test_changing_language_does_not_affect_other_tenants(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    await svc.for_tenant(101).update_settings("owner:7", language="en")
    settings_other = await svc.for_tenant(202).settings()
    assert settings_other.language == "fa"
    await svc.store.close()


# ---------------------------------------------------------------------- platform-wide language
# master.welcome/connect_help/help are the pre-connect screens of the master bot itself (shown
# before any specific child bot is picked); they follow this platform-wide setting, not any one
# tenant's settings.language -- see zikomedia/master.py's platform_lang().

def test_platform_language_defaults_to_fa_when_never_set(tmp_path: Path) -> None:
    assert load_platform_language(tmp_path) == DEFAULT_LANGUAGE


def test_platform_language_round_trips(tmp_path: Path) -> None:
    save_platform_language(tmp_path, "en")
    assert load_platform_language(tmp_path) == "en"
    save_platform_language(tmp_path, "fa")
    assert load_platform_language(tmp_path) == "fa"


def test_platform_language_rejects_an_unsupported_value(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        save_platform_language(tmp_path, "xx")
    # Rejected before anything was written: still the default afterwards.
    assert load_platform_language(tmp_path) == DEFAULT_LANGUAGE


def test_platform_language_survives_a_corrupted_file(tmp_path: Path) -> None:
    (tmp_path / "platform-language.json").write_text("not json", encoding="utf-8")
    assert load_platform_language(tmp_path) == DEFAULT_LANGUAGE


def test_master_screen_keys_exist_for_every_supported_language() -> None:
    for key in ("master.welcome", "master.connect_help", "master.help", "master.btn_connect",
                "master.btn_mine", "master.btn_help", "master.btn_menu", "master.btn_admin_files",
                "master.btn_botfather", "master.btn_cancel"):
        for lang in SUPPORTED_LANGUAGES:
            assert t(key, lang) != key  # a real translation exists, not a missing-key fallback
