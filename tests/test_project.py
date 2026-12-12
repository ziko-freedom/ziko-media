"""Project hygiene: separate from ZIKO, installer syntax, service paths."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_no_dependency_on_ziko() -> None:
    for path in (ROOT / "zikomedia").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "from app" not in text and "import app" not in text, path
        assert "ziko-assistant" not in text and "ZIKO_" not in text, path
    for name in ("install.sh", "deploy/ziko-media.service", "scripts/uninstall.sh"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "ziko-assistant" not in text and "ziko.service" not in text, name


@pytest.mark.parametrize("script", ["install.sh", "scripts/uninstall.sh", "scripts/publish-and-update.sh"])
def test_shell_scripts_parse(script: str) -> None:
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    assert subprocess.run(["bash", "-n", str(ROOT / script)], check=False).returncode == 0


def test_service_matches_installer_paths() -> None:
    unit = (ROOT / "deploy/ziko-media.service").read_text(encoding="utf-8")
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    for value in ("/opt/ziko-media", "/etc/ziko-media/ziko-media.env", "/var/lib/ziko-media"):
        assert value in unit and value in installer
    assert "User=ziko-media" in unit and "ProtectSystem=strict" in unit
    assert "-m zikomedia.main" in unit


def test_service_has_the_additional_hardening() -> None:
    unit = (ROOT / "deploy/ziko-media.service").read_text(encoding="utf-8")
    for directive in ("RestrictNamespaces=true", "ProtectProc=invisible", "MemoryMax=", "TasksMax=",
                      "SystemCallFilter=~@privileged"):
        assert directive in unit, directive


def test_installer_supports_rollback() -> None:
    """install.sh --update must record the pre-update commit, and --rollback (plus an automatic
    rollback when a just-updated service fails to start) must be able to use it -- a real
    git/systemctl round trip needs root and is not exercised here, but every piece this depends
    on (the flag, the recorded commit file, the reset command) must be present and wired up."""
    text = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert '--rollback' in text
    assert "PRE_UPDATE_COMMIT_FILE" in text
    assert 'git -C "$APP_DIR" rev-parse HEAD >"$PRE_UPDATE_COMMIT_FILE"' in text
    assert text.count('git -C "$APP_DIR" reset --quiet --hard') >= 3  # update, rollback, auto-rollback
    assert "rolling back the code automatically" in text


def test_legal_commands_are_registered_in_every_bots_command_menu() -> None:
    """Regression for finding #4 of the 1.6.0 review: /privacy, /terms, /paysupport and
    /delete_my_data had working handlers (zikomedia/bot.py) but were never passed to
    set_my_commands anywhere, so they stayed invisible in Telegram's own command menu for both
    the master bot (main.py) and every child/file bot (runner.py)."""
    legal = ("privacy", "terms", "paysupport", "delete_my_data")
    main_src = (ROOT / "zikomedia" / "main.py").read_text(encoding="utf-8")
    runner_src = (ROOT / "zikomedia" / "runner.py").read_text(encoding="utf-8")
    for cmd in legal:
        assert f'command="{cmd}"' in runner_src, f"{cmd} missing from runner.py's set_my_commands"
        # main.py registers two scopes (default + per-admin BotCommandScopeChat); both must list it.
        assert main_src.count(f'command="{cmd}"') >= 2, f"{cmd} missing from one of main.py's command scopes"


def test_update_resolves_a_version_tag_instead_of_trusting_the_bare_branch_tip() -> None:
    """Regression for S5 of the 1.6.0 review: --update (and a fresh clone) used to run
    `git fetch` + `git reset --hard origin/$BRANCH` straight away -- whatever the floating
    branch tip happened to be at that exact moment, with no version or signature check at all.
    resolve_update_target() (1.6.1) resolves a real `vX.Y.Z` release tag and checks its GPG
    signature when one exists; callers must use ITS result, not the raw branch ref, and must
    check its exit status since a `die` inside it only kills the command-substitution subshell."""
    text = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "resolve_update_target()" in text
    assert "verify-tag" in text
    assert "ZM_REQUIRE_SIGNED_TAG" in text
    # No remaining call site resets straight to the unverified branch ref -- every reset in the
    # code-update section must go through $update_target, resolve_update_target()'s own output.
    assert 'reset --quiet --hard "origin/$BRANCH"' not in text
    assert text.count('reset --quiet --hard "$update_target"') == 2  # update path + fresh clone
    # Every caller of resolve_update_target() in a command substitution must check its exit
    # status (the "|| die" right after it) -- a bare assignment would silently continue with an
    # empty/stale $update_target if the subshell's die() fired.
    assert text.count('"$(resolve_update_target "$APP_DIR" "$BRANCH")" \\\n    || die') == 2


def test_publish_script_refuses_secrets_gates_tests_and_signs_tags_when_possible() -> None:
    """Regression for finding #7 of the 1.6.0 review: `git add -A` staged everything with no
    check, pushed straight to main with no test gate, and tagged without ever signing."""
    text = (ROOT / "scripts" / "publish-and-update.sh").read_text(encoding="utf-8")
    # Secret-file guard, before the commit.
    assert "ZM_ALLOW_SENSITIVE_COMMIT" in text
    assert text.index("git diff --cached --name-only") < text.index('git commit -q -m "ZIKO Media $VERSION"')
    # Test gate, before the commit (1.6.2: and with the project's own venv, not just python3).
    assert "ZM_SKIP_TESTS" in text and '"$py" -m pytest -q' in text and ".venv/bin/python" in text
    push = text.index('git push -q -u origin "$BRANCH"')
    assert text.index('"$py" -m pytest -q') < text.index('git commit -q -m "ZIKO Media $VERSION"') < push
    # Signed tag when the operator has a signing key configured; same TAG either way.
    assert "git tag -s" in text and "user.signingkey" in text
    assert text.index('git tag -s "$TAG"') < push


def test_publish_script_refuses_changed_code_under_an_existing_tag() -> None:
    """F-14 of the 1.6.1 audit: publishing changed code without bumping the version pushed a
    commit that servers never deploy (update only moves to a NEW vX.Y.Z tag). F-15: the branch
    was hard-coded to main and a fresh folder could not push onto existing remote history."""
    text = (ROOT / "scripts" / "publish-and-update.sh").read_text(encoding="utf-8")
    assert "already exists for different code; bump the version" in text
    assert 'git diff --cached --quiet "$tagged" --' in text
    assert "version mismatch" in text  # __init__.py and pyproject.toml must agree
    assert 'git reset -q --soft "origin/$BRANCH"' in text
    assert "git push -u origin main" not in text
    assert 'sudo ZM_BRANCH="$BRANCH" ziko-media update' in text


def test_rollback_brings_the_database_schema_back_with_the_code() -> None:
    """F-03 of the 1.6.1 audit: code-only rollback left a database migrated by the newer release,
    which the older code refuses to open. Both rollback paths must call ensure_db_fits_code
    after moving the code back and before starting the service."""
    text = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "ensure_db_fits_code() {" in text
    assert 'snap="$db.pre-v${code_v}-upgrade.bak"' in text  # name written by store.py
    rollback = text[text.index('if [[ "$ROLLBACK" -eq 1 ]]; then'):]
    assert rollback.index("ensure_db_fits_code") < rollback.index('systemctl restart "$SERVICE"')
    auto = text[text.index("rolling back the code automatically"):]
    assert auto.index("ensure_db_fits_code") < auto.index('systemctl restart "$SERVICE"')
    store_src = (ROOT / "zikomedia" / "store.py").read_text(encoding="utf-8")
    assert 'f"{self.path.name}.pre-v{current_version}-upgrade.bak"' in store_src


def test_installer_runs_from_a_private_copy() -> None:
    """`git reset --hard` rewrites install.sh while bash is still reading it; it re-executes
    itself from a temporary copy first."""
    text = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert text.index('exec bash "$ZM_INSTALL_COPY" "$@"') < text.index("git -C")


def test_ci_runs_on_release_branches() -> None:
    """F-05 of the 1.6.1 audit: pushes to release/* were never tested."""
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert '"release/**"' in text and "scripts/publish-and-update.sh" in text


def test_no_inline_scripts_or_event_handlers_in_web_pages() -> None:
    """F-01/F-10 of the 1.6.1 audit: the CSP blocks inline <script> and onclick=..., so the
    fragment login and the delete confirmation silently did nothing."""
    import ast
    src = (ROOT / "zikomedia" / "web.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    docstrings = {id(node.value) for node in ast.walk(tree)
                  if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    literals = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
                and isinstance(node.value, str) and id(node) not in docstrings]
    for text in literals:  # every HTML fragment the server can emit (comments/docstrings excluded)
        assert "<script>" not in text and not re.search(r"\son[a-z]+=", text), text[:80]
    assert "script-src 'self'" in src


def test_audit_reports_live_under_docs_audits() -> None:
    """K-09 of the 1.6.3 audit: release audits were committed to the repository root."""
    assert not list(ROOT.glob("AUDIT-*.md"))
    assert (ROOT / "docs" / "audits" / "AUDIT-ziko-media-1.6.3.md").is_file()


def test_the_1_6_4_bridge_only_reads_the_1_7_0_formats() -> None:
    """1.6.4 must never WRITE ZMBLB2 blobs, zmc1 columns or key-store rows: only 1.7.0 does,
    so a rollback 1.7.0 -> 1.6.4 is safe and 1.6.4 itself never produces data 1.6.3 cannot read."""
    for path in (ROOT / "zikomedia").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "MAGIC_V2 +" not in text and 'b"ZMBLB2" +' not in text, path
        assert '"zmc1:" +' not in text and "PREFIX + base64" not in text, path
        assert "INSERT INTO deks" not in text and "INSERT INTO key_refs" not in text, path
        assert "INSERT INTO jobs" not in text and "INSERT INTO deletion_requests" not in text, path
    keystore_src = (ROOT / "zikomedia" / "keystore.py").read_text(encoding="utf-8")
    assert "mode=ro" in keystore_src and ".encrypt(" not in keystore_src


def test_the_suite_has_no_forced_exit() -> None:
    """B-05 (1.6.5): os._exit() in conftest.py hid leaked aiosqlite threads; it must not return."""
    conftest = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "os._exit(" not in conftest
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "timeout -k 15 300 python -m pytest" in ci


def test_the_daily_backup_timer_is_shipped_installed_and_removed() -> None:
    """1.6.5-c2: daily verified backup via systemd; catch-up after a reboot; removed again by a
    rollback to code that has no `backup --scheduled`, and by uninstall."""
    timer = (ROOT / "deploy" / "ziko-media-backup.timer").read_text(encoding="utf-8")
    unit = (ROOT / "deploy" / "ziko-media-backup.service").read_text(encoding="utf-8")
    assert "Persistent=true" in timer and "OnCalendar=" in timer and "WantedBy=timers.target" in timer
    assert "ExecStart=/usr/local/bin/ziko-media backup --scheduled" in unit and "Type=oneshot" in unit
    assert "ProtectSystem=strict" in unit and "ReadWritePaths=/var/backups/ziko-media /var/lib/ziko-media" in unit
    install = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert install.count("sync_backup_timer") == 4  # definition + install + rollback + auto-rollback
    assert "enable --quiet --now ziko-media-backup.timer" in install
    uninstall = (ROOT / "scripts" / "uninstall.sh").read_text(encoding="utf-8")
    assert "ziko-media-backup.timer" in uninstall


def test_the_bots_no_longer_advertise_the_web_panel() -> None:
    """1.6.6 (owner decision): no web-panel button in the master bot's settings, no /panel in any
    command menu, no /panel hints in bot messages. The typed /panel command is kept for now: it
    is the only way to review abuse reports and edit link limits until Telegram equivalents
    exist (step 2), after which the panel code itself is removed (step 3)."""
    src = {p.name: p.read_text(encoding="utf-8") for p in (ROOT / "zikomedia").glob("*.py")}
    assert '"setup.btn_web_panel", lang), "panel")' not in src["setup_panel.py"]
    assert 'command="panel"' not in src["main.py"] and 'command="panel"' not in src["runner.py"]
    for name in ("bot.py", "child.py"):
        assert ": /panel" not in src[name], name


def test_no_automatic_caddy_detection() -> None:
    """1.6.7 (owner decision): the CLI no longer looks for Caddy containers via docker."""
    cli_src = (ROOT / "zikomedia" / "cli.py").read_text(encoding="utf-8")
    assert "docker_gateway" not in cli_src and "caddy" not in cli_src.lower()
