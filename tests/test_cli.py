"""Management panel helpers (pure functions; no systemd, no root)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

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
