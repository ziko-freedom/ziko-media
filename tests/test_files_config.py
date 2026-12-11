"""ZIKO Media configuration from the environment."""
from __future__ import annotations

from pathlib import Path

import pytest

from zikomedia.config import FilesConfig, FilesConfigError, load_or_create_secret


def test_disabled_by_default(tmp_path: Path) -> None:
    config = FilesConfig.from_env({}, data_dir=tmp_path)
    assert not config.enabled and config.db_path == tmp_path / "files.sqlite3"
    assert config.max_file_mb == 20 and config.bind_host == "127.0.0.1"


def test_public_host_requires_https(tmp_path: Path) -> None:
    env = {"ZM_ENABLED": "1", "ZM_PUBLIC_URL": "http://files.example.com"}
    with pytest.raises(FilesConfigError):
        FilesConfig.from_env(env, data_dir=tmp_path)
    env["ZM_PUBLIC_URL"] = "https://files.example.com/"
    config = FilesConfig.from_env(env, data_dir=tmp_path)
    assert config.public_url == "https://files.example.com" and config.telegram_url_buttons
    assert config.secure_cookies


@pytest.mark.parametrize(("name", "value"), [
    ("ZM_BIND", "nonsense"), ("ZM_BIND", "127.0.0.1:99999"), ("ZM_MAX_MB", "-5"), ("ZM_MAX_MB", "2001"),
    ("ZM_BACKEND", "s3"), ("ZM_DEFAULT_EXPIRY_DAYS", "9999"),
    ("ZM_PUBLIC_URL", "ftp://x"),
])
def test_invalid_values_are_rejected(tmp_path: Path, name: str, value: str) -> None:
    with pytest.raises(FilesConfigError):
        FilesConfig.from_env({name: value}, data_dir=tmp_path)


def test_zero_max_mb_means_telegram_only_and_is_valid(tmp_path: Path) -> None:
    """0 is a real, supported value now (added after this test's siblings above were written to
    treat 0 as invalid): it means every file is delivered through Telegram only, never stored on
    this server or given a web link -- not an error."""
    config = FilesConfig.from_env({"ZM_MAX_MB": "0"}, data_dir=tmp_path)
    assert config.max_file_mb == 0


def test_secret_key_is_created_once_with_strict_mode(tmp_path: Path) -> None:
    path = tmp_path / "files-secret.key"
    first = load_or_create_secret(path)
    assert len(first) == 32 and load_or_create_secret(path) == first
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_cli_status_reads_the_database_read_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import sqlite3

    from zikomedia import status as cli
    from zikomedia.migrations import MIGRATIONS
    db = sqlite3.connect(tmp_path / "files.sqlite3")
    db.executescript(MIGRATIONS[0][1] + "\nPRAGMA user_version=1;")
    db.close()
    assert cli.cmd_status({"ZM_ENABLED": "1"}, tmp_path) == 0
    out = capsys.readouterr().out
    assert "schema            v1" in out and "files             0" in out
    assert cli.cmd_status({"ZM_MAX_MB": "-5"}, tmp_path) == 1  # still a genuinely invalid config


def test_trusted_proxies(tmp_path: Path) -> None:
    config = FilesConfig.from_env({"ZM_TRUSTED_PROXIES": "10.250.250.0/24, 127.0.0.1"}, data_dir=tmp_path)
    assert config.trusted_proxies == ("10.250.250.0/24", "127.0.0.1/32")
    with pytest.raises(FilesConfigError):
        FilesConfig.from_env({"ZM_TRUSTED_PROXIES": "not-a-net"}, data_dir=tmp_path)


def test_blob_encryption_is_opt_in_and_configurable(tmp_path: Path) -> None:
    """S10 of the 1.6.0 review: blobs sat on disk as plain bytes. Opt-in (default OFF) in 1.6.x:
    the key still lives in the data dir and in every backup (F-08 of the 1.6.1 audit)."""
    assert not FilesConfig.from_env({}, data_dir=tmp_path).encrypt_blobs  # opt-in until 1.7.0 (F-08)
    assert not FilesConfig.from_env({"ZM_ENCRYPT_BLOBS": "0"}, data_dir=tmp_path).encrypt_blobs
    assert FilesConfig.from_env({"ZM_ENCRYPT_BLOBS": "1"}, data_dir=tmp_path).encrypt_blobs


def test_with_blob_key_sets_only_the_blob_key(tmp_path: Path) -> None:
    base = FilesConfig.from_env({}, data_dir=tmp_path)
    updated = base.with_blob_key(b"k" * 32)
    assert updated.blob_key == b"k" * 32
    assert base.blob_key == b""  # frozen dataclass: the original is untouched
