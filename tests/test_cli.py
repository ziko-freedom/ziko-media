"""Management panel helpers (pure functions; no systemd, no root)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from zikomedia import cli


def test_env_values_are_updated_in_place(tmp_path: Path) -> None:
    env = tmp_path / "ziko-media.env"
    env.write_text("# comment\nZM_BOT_TOKEN=secret\nZM_BIND=127.0.0.1:8095\n", encoding="utf-8")
    cli.set_env_values(env, {"ZM_BIND": "10.250.250.1:8095", "ZM_TRUSTED_PROXIES": "10.250.250.0/24"})
    text = env.read_text(encoding="utf-8")
    assert text.startswith("# comment\nZM_BOT_TOKEN=secret\n")
    assert "ZM_BIND=10.250.250.1:8095" in text and "ZM_TRUSTED_PROXIES=10.250.250.0/24" in text
    assert text.count("ZM_BIND=") == 1
    cli.set_env_values(env, {"ZM_TRUSTED_PROXIES": None})
    assert "ZM_TRUSTED_PROXIES" not in env.read_text(encoding="utf-8")
    assert oct(env.stat().st_mode & 0o777) == "0o640"


def test_bots_can_be_listed_and_toggled(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "bots.sqlite3")
    db.execute("CREATE TABLE bots (bot_id INTEGER PRIMARY KEY, user_id INTEGER, username TEXT, token TEXT, "
               "enabled INTEGER, created_at TEXT)")
    db.execute("INSERT INTO bots VALUES (1, 7, 'a_bot', 'x', 1, '2026')")
    db.commit()
    db.close()
    values = {"ZM_DATA_DIR": str(tmp_path)}
    rows = cli.registry_rows(values)
    assert rows == [{"bot_id": 1, "user_id": 7, "username": "a_bot", "enabled": 1, "created_at": "2026"}]
    assert cli.set_bot_enabled(values, 1, False) and cli.registry_rows(values)[0]["enabled"] == 0
    assert not cli.set_bot_enabled(values, 99, True)
    assert "token" not in rows[0]  # the CLI never reads tokens


def test_center_handles_ansi_colored_text() -> None:
    assert cli._center("abc", 7) == "  abc  "
    assert cli._center("abcdefgh", 4) == "abcd"  # longer than the cell: trimmed, not overflowed
    colored = "\033[32mok\033[0m"  # visible length 2, raw length much longer
    centered = cli._center(colored, 6)
    assert cli.visible(centered) == 6 and colored in centered


def test_cards_row_renders_a_fixed_width_table(capsys: object) -> None:
    cli.cards_row([("A", "1", "x"), ("B", "2", "y")])
    out = capsys.readouterr().out  # type: ignore[attr-defined]
    lines = out.splitlines()
    assert len(lines) == 5  # top border, title row, value row, caption row, bottom border
    widths = {len(line) for line in lines}
    assert len(widths) == 1  # every line is exactly as wide as every other


def test_bots_table_lines_lists_bots_with_usage(tmp_path: Path, monkeypatch: object) -> None:
    db = sqlite3.connect(tmp_path / "bots.sqlite3")
    db.execute("CREATE TABLE bots (bot_id INTEGER PRIMARY KEY, user_id INTEGER, username TEXT, token TEXT, "
               "enabled INTEGER, created_at TEXT)")
    db.execute("INSERT INTO bots VALUES (42, 7, 'up_bot', 'x', 1, '2026')")
    db.commit()
    db.close()
    import zikomedia.status as status_mod
    monkeypatch.setattr(status_mod, "per_tenant_usage",
                        lambda path: {42: {"files": 3, "stored": 1024, "downloads": 9}})
    values = {"ZM_DATA_DIR": str(tmp_path)}
    lines = cli.bots_table_lines(values)
    assert any("up_bot" in line and "3" in line and "9" in line for line in lines)


def test_bots_table_lines_without_any_bots(tmp_path: Path) -> None:
    values = {"ZM_DATA_DIR": str(tmp_path)}
    lines = cli.bots_table_lines(values)
    assert len(lines) == 1 and "no child bots" in lines[0]


def test_master_bot_username_reads_the_startup_log_line(monkeypatch: object) -> None:
    class FakeResult:
        stdout = (
            "some other line\n"
            "INFO zikomedia.main: ZIKO Media 1.3.3 starting as @first_bot\n"
            "INFO zikomedia.main: ZIKO Media 1.3.3 starting as @second_bot\n"  # a later restart
        )
    monkeypatch.setattr(cli, "run", lambda argv, timeout=30: FakeResult())
    assert cli.master_bot_username() == "second_bot"  # the MOST RECENT startup, not the first


def test_master_bot_username_empty_when_journal_unavailable(monkeypatch: object) -> None:
    def boom(argv: object, timeout: int = 30) -> object:
        raise OSError("journalctl not found")
    monkeypatch.setattr(cli, "run", boom)
    assert cli.master_bot_username() == ""


def test_panel_values_are_shared_with_the_bot(tmp_path: Path) -> None:
    from zikomedia import runtime_config
    values = {"ZM_DATA_DIR": str(tmp_path)}
    cli.save_panel(values, {"ZM_MAX_MB": "10"})
    assert runtime_config.load(tmp_path) == {"ZM_MAX_MB": "10"} == cli.panel_values(values)


def test_menu_choice_parsing() -> None:
    answers = iter(["2", "x", ""])
    menu = cli.Menu(inp=lambda _prompt: next(answers))
    assert menu.choose("t", ["a", "b"]) == 1
    assert menu.choose("t", ["a", "b"]) is None
    assert menu.ask("q", "default") == "default"


def test_human_and_bar() -> None:
    assert cli.human(1536) == "1.5 KB"
    assert "50.0%" in cli.bar(50)


def test_terminal_output_is_ascii_only() -> None:
    """Persian (right-to-left) text and emoji break SSH terminals: operator tools stay ASCII."""
    root = Path(__file__).resolve().parents[1]
    for name in ("zikomedia/cli.py", "zikomedia/status.py", "install.sh", "scripts/uninstall.sh"):
        text = (root / name).read_text(encoding="utf-8")
        assert all(ord(ch) < 128 for ch in text), name


def test_domain_validation_matches_the_bot() -> None:
    assert cli.normalize_domain("Files.Example.com/") == ("https://files.example.com", "")
    for bad in ("", "http://x.com", "localhost", "1.2.3.4", "https://x.com/path"):
        assert cli.normalize_domain(bad)[0] is None, bad


def test_box_pads_coloured_lines() -> None:
    assert cli.visible("\033[32mok\033[0m") == 2


def _write(path: Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_backup_excludes_bot_api_cache_and_can_be_restored(tmp_path: Path, monkeypatch: object) -> None:
    monkeypatch.setattr(cli, "BACKUP_DIR", tmp_path / "backups")  # type: ignore[attr-defined]
    live = tmp_path / "live"
    _write(live / "bot-tokens.key", b"secret-key-bytes")
    _write(live / "notes.txt", b"settings")
    _write(live / "bot-api" / "cache.bin", b"x" * 1000)  # must be excluded: large, re-creatable
    values = {"ZM_DATA_DIR": str(live)}

    target = cli.backup_now(values)
    assert target is not None and target.is_file()
    import tarfile
    with tarfile.open(target) as tar:
        names = tar.getnames()
    assert "bot-tokens.key" in names and "notes.txt" in names
    assert not any("bot-api" in n for n in names)

    extracted = tmp_path / "extracted"
    cli.restore_backup(target, extracted)
    assert (extracted / "bot-tokens.key").read_bytes() == b"secret-key-bytes"
    assert (extracted / "notes.txt").read_bytes() == b"settings"


def test_restore_over_live_data_keeps_a_safety_copy(tmp_path: Path, monkeypatch: object) -> None:
    monkeypatch.setattr(cli, "BACKUP_DIR", tmp_path / "backups")  # type: ignore[attr-defined]
    live = tmp_path / "live"
    _write(live / "notes.txt", b"original")
    values = {"ZM_DATA_DIR": str(live)}
    target = cli.backup_now(values)
    assert target is not None

    (live / "notes.txt").write_bytes(b"drifted after the backup")

    safety = cli.restore_backup_over_live_data(values, target)
    assert (live / "notes.txt").read_bytes() == b"original"  # restored
    assert (safety / "notes.txt").read_bytes() == b"drifted after the backup"  # nothing lost


def test_restore_refuses_a_path_traversal_archive(tmp_path: Path) -> None:
    import io
    import tarfile
    evil = tmp_path / "evil.tar.gz"
    with tarfile.open(evil, "w:gz") as tar:
        data = b"pwned"
        info = tarfile.TarInfo(name="../../etc/passwd")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(cli.StorageRestoreError):
        cli.restore_backup(evil, tmp_path / "target")


def test_pre_update_backup_is_findable_outside_the_normal_rotation(tmp_path: Path, monkeypatch: object) -> None:
    monkeypatch.setattr(cli, "BACKUP_DIR", tmp_path / "backups")  # type: ignore[attr-defined]
    live = tmp_path / "live"
    _write(live / "notes.txt", b"v1")
    values = {"ZM_DATA_DIR": str(live)}
    assert cli.latest_pre_update_backup() is None
    pre = cli.pre_update_backup(values)
    assert pre is not None and pre.is_file()
    assert cli.latest_pre_update_backup() == pre


def test_declining_the_backup_key_confirmation_saves_nothing(tmp_path: Path, monkeypatch: object) -> None:
    """Regression for the 1.6.0 key-loss bug: if the operator does not confirm having saved the
    private key, the public key must NOT end up on disk either -- otherwise a later run reuses
    that orphaned public key silently and the private key (shown only that one time) is gone for
    good. See zikomedia/cli.py::ensure_backup_keypair."""
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(cli, "BACKUP_DIR", backup_dir)  # type: ignore[attr-defined]
    monkeypatch.setattr(cli, "BACKUP_PUBLIC_KEY", backup_dir / "backup-public-key.pem")  # type: ignore[attr-defined]

    class _DecliningMenu:
        def confirm(self, prompt: str) -> bool:
            return False

    result = cli.ensure_backup_keypair(_DecliningMenu())  # type: ignore[arg-type]
    assert result is None
    assert not cli.BACKUP_PUBLIC_KEY.exists()  # type: ignore[attr-defined]


def test_confirming_the_backup_key_saves_the_public_key_once(tmp_path: Path, monkeypatch: object) -> None:
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(cli, "BACKUP_DIR", backup_dir)  # type: ignore[attr-defined]
    monkeypatch.setattr(cli, "BACKUP_PUBLIC_KEY", backup_dir / "backup-public-key.pem")  # type: ignore[attr-defined]

    class _ConfirmingMenu:
        def confirm(self, prompt: str) -> bool:
            return True

    public_pem = cli.ensure_backup_keypair(_ConfirmingMenu())  # type: ignore[arg-type]
    assert public_pem is not None
    assert cli.BACKUP_PUBLIC_KEY.is_file()  # type: ignore[attr-defined]
    # A second call (key already on disk) returns the same bytes without asking again.
    assert cli.ensure_backup_keypair(_ConfirmingMenu()) == public_pem  # type: ignore[arg-type]


class _ConfirmingMenu:
    def confirm(self, prompt: str) -> bool:
        return True


def test_export_encrypted_backup_returns_both_paths_and_leaves_plaintext_in_place(
        tmp_path: Path, monkeypatch: object) -> None:
    """Regression: export_encrypted_backup used to return only the .enc path, so the CLI menu
    could not tell the operator that the plaintext backup it was built from -- holding the same
    secrets -- is still sitting on disk (not deleted; Rollback needs it)."""
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(cli, "BACKUP_DIR", backup_dir)  # type: ignore[attr-defined]
    monkeypatch.setattr(cli, "BACKUP_PUBLIC_KEY", backup_dir / "backup-public-key.pem")  # type: ignore[attr-defined]
    live = tmp_path / "live"
    _write(live / "notes.txt", b"v1")
    values = {"ZM_DATA_DIR": str(live)}

    result = cli.export_encrypted_backup(_ConfirmingMenu(), values)  # type: ignore[arg-type]
    assert result is not None
    encrypted, plaintext = result
    assert encrypted.name == plaintext.name + ".enc"
    assert encrypted.is_file() and plaintext.is_file()  # plaintext is NOT deleted


def test_rotation_keeps_the_newest_verified_backups_and_never_deletes_encrypted_exports(
        tmp_path: Path, monkeypatch: object) -> None:
    """1.6.5-c: BACKUP_KEEP regular archives (with their .sha256) are kept; *.enc exports are the
    operator's to delete (decision of 2026-12-12; until 1.6.4 they were rotated out too)."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    monkeypatch.setattr(cli, "BACKUP_DIR", backup_dir)  # type: ignore[attr-defined]
    for i in range(cli.BACKUP_KEEP + 2):
        old = backup_dir / f"ziko-media-20260101T00000{i}Z.tar.gz"
        old.write_bytes(b"old")
        old.with_name(old.name + ".sha256").write_text("x  y\n")
        old.with_name(old.name + ".enc").write_bytes(b"enc")
    live = tmp_path / "live"
    _write(live / "notes.txt", b"v1")
    newest = cli.backup_now({"ZM_DATA_DIR": str(live)})
    assert newest is not None
    regular = sorted(backup_dir.glob("ziko-media-*.tar.gz"))
    assert len(regular) == cli.BACKUP_KEEP and regular[-1] == newest
    sidecars = {p.name.removesuffix(".sha256") for p in backup_dir.glob("ziko-media-*.tar.gz.sha256")}
    assert sidecars == {p.name for p in regular}
    assert len(list(backup_dir.glob("*.tar.gz.enc"))) == cli.BACKUP_KEEP + 2  # untouched


def test_decrypt_backup_cli_command_round_trips_an_export(tmp_path: Path) -> None:
    """The decrypt-backup subcommand (added in 1.6.1) is the first actual way to run
    backup_crypto.py::decrypt_file -- in 1.6.0 that function existed but nothing ever called it,
    and the only documented path was a hand-typed Python snippet in docs/ARCHITECTURE.md."""
    from zikomedia.backup_crypto import encrypt_file, generate_keypair
    private_pem, public_pem = generate_keypair()
    key_file = tmp_path / "backup-private-key.pem"
    key_file.write_bytes(private_pem)
    plain = tmp_path / "ziko-media-20261205T000000Z.tar.gz"
    plain.write_bytes(b"not actually a tar, just bytes for this test")
    enc = tmp_path / "ziko-media-20261205T000000Z.tar.gz.enc"
    encrypt_file(plain, enc, public_pem)

    out = tmp_path / "decrypted.tar.gz"
    code = cli.main(["decrypt-backup", "--in", str(enc), "--key", str(key_file), "--out", str(out)])
    assert code == 0
    assert out.read_bytes() == plain.read_bytes()


def test_rollback_restores_data_then_rolls_code_back_with_the_recorded_commit(
        tmp_path: Path, monkeypatch: object) -> None:
    """F-03 of the 1.6.1 audit: Rollback restored the data and restarted the NEWER code, which
    simply migrated it forward again. Now: stop, restore data, put back the pre-update commit
    (the backup predates it), then hand over to install.sh --rollback -- never a start between."""
    monkeypatch.setattr(cli, "BACKUP_DIR", tmp_path / "backups")  # type: ignore[attr-defined]
    live = tmp_path / "live"
    _write(live / "notes.txt", b"before-update")
    values = {"ZM_DATA_DIR": str(live)}
    archive = cli.pre_update_backup(values)
    assert archive is not None
    _write(live / "notes.txt", b"after-update")
    _write(live / cli.PRE_UPDATE_COMMIT, b"0123456789abcdef0123456789abcdef01234567\n")
    events: list[str] = []
    monkeypatch.setattr(cli, "restart_service", lambda action="restart": events.append(action) or 0)  # type: ignore[attr-defined]
    monkeypatch.setattr(cli.subprocess, "call", lambda argv: events.append(" ".join(argv[-1:])) or 0)  # type: ignore[attr-defined]
    assert cli.rollback_code_and_data(values, archive) == 0
    assert events == ["stop", "--rollback"]  # no start/restart of the newer code in between
    assert (live / "notes.txt").read_bytes() == b"before-update"
    assert (live / cli.PRE_UPDATE_COMMIT).read_text().strip() == "0123456789abcdef0123456789abcdef01234567"


def test_pre_update_backups_are_bounded(tmp_path: Path, monkeypatch: object) -> None:
    """Every Update used to add one more full data copy outside any rotation, forever."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    monkeypatch.setattr(cli, "BACKUP_DIR", backup_dir)  # type: ignore[attr-defined]
    for i in range(cli.PRE_UPDATE_KEEP + 2):
        (backup_dir / f"pre-update-ziko-media-20260101T00000{i}Z.tar.gz").write_bytes(b"x")
    live = tmp_path / "live"
    _write(live / "notes.txt", b"v1")
    newest = cli.pre_update_backup({"ZM_DATA_DIR": str(live)})
    kept = sorted(backup_dir.glob("pre-update-ziko-media-*.tar.gz"))
    assert len(kept) == cli.PRE_UPDATE_KEEP and kept[-1] == newest


def test_cli_main_reads_the_env_before_running_a_command(monkeypatch: object) -> None:
    """A truncated `values = read_env()` line in main() made every root command crash."""
    import inspect
    src = inspect.getsource(cli.main)
    assert "    values = read_env()\n" in src


def test_a_failed_code_rollback_never_leaves_the_service_stopped(tmp_path: Path, monkeypatch: object) -> None:
    """B-03 of the 1.6.3 audit: install.sh --rollback can exit before starting anything (e.g. the
    recorded commit is missing); the service must be started again, not left down."""
    monkeypatch.setattr(cli, "BACKUP_DIR", tmp_path / "backups")  # type: ignore[attr-defined]
    live = tmp_path / "live"
    _write(live / "notes.txt", b"before-update")
    values = {"ZM_DATA_DIR": str(live)}
    archive = cli.pre_update_backup(values)
    assert archive is not None
    _write(live / cli.PRE_UPDATE_COMMIT, b"0123456789abcdef0123456789abcdef01234567\n")
    events: list[str] = []
    monkeypatch.setattr(cli, "restart_service", lambda action="restart": events.append(action) or 0)  # type: ignore[attr-defined]
    monkeypatch.setattr(cli.subprocess, "call", lambda argv: events.append(argv[-1]) or 1)  # type: ignore[attr-defined]
    monkeypatch.setattr(cli, "service_state", lambda: "inactive")  # type: ignore[attr-defined]
    assert cli.rollback_code_and_data(values, archive) == 1
    assert events == ["stop", "--rollback", "start"]


def test_status_reports_the_backup_directory(tmp_path: Path, capsys: object) -> None:
    import json
    import os
    import time

    from zikomedia import status
    backups = tmp_path / "backups"
    assert status.backup_summary(backups)["state"] == "none"
    backups.mkdir()
    old = backups / "ziko-media-20260101T000000Z.tar.gz"
    new = backups / "ziko-media-20260102T000000Z.tar.gz"
    for p in (old, new, backups / "pre-update-ziko-media-20260102T000000Z.tar.gz",
              backups / "ziko-media-20260102T000000Z.tar.gz.enc"):
        p.write_bytes(b"x" * 10)
    now = time.time()
    os.utime(old, (now - 100 * 3600, now - 100 * 3600))
    os.utime(new, (now - 3600, now - 3600))
    summary = status.backup_summary(backups, now=now)
    assert summary["state"] == "ok" and summary["latest"] == new.name
    assert (summary["regular"], summary["pre_update"], summary["encrypted_exports"]) == (2, 1, 1)
    assert summary["total_bytes"] == 40
    os.utime(new, (now - 72 * 3600, now - 72 * 3600))
    assert status.backup_summary(backups, now=now)["state"] == "stale"
    assert status.cmd_status({}, tmp_path, as_json=True, backup_dir=backups) == 0
    report = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert report["backups"]["regular"] == 2
    status.cmd_status({}, tmp_path, backup_dir=tmp_path / "missing")
    assert "NO BACKUP YET" in capsys.readouterr().out  # type: ignore[attr-defined]
