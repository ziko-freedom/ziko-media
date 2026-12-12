"""1.6.5-c: atomic, verifiable backups (zikomedia/backups.py) and their CLI wiring."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tarfile
from pathlib import Path

import pytest

from zikomedia import backups, cli


def _make_source(root: Path) -> Path:
    live = root / "live"
    (live / "files" / "t101" / "ab").mkdir(parents=True)
    (live / "files" / "t101" / "ab" / "blob1").write_bytes(b"blob-data" * 1000)
    (live / "files" / "incoming").mkdir()
    (live / "files" / "incoming" / "x.part").write_bytes(b"partial upload")  # not archived
    (live / "bot-tokens.key").write_bytes(b"k" * 44)
    (live / "notes.txt").write_text("hello", encoding="utf-8")
    db = sqlite3.connect(live / "files.sqlite3")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    db.executemany("INSERT INTO t (name) VALUES (?)", [(f"n{i}",) for i in range(500)])
    db.execute("PRAGMA user_version=13")
    db.commit()
    db.close()
    return live


def _tree(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and not p.name.endswith(("-wal", "-shm"))
            and p.suffix != ".sqlite3"}


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, dict[str, str]]:
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(cli, "BACKUP_DIR", backup_dir)
    live = _make_source(tmp_path)
    return live, backup_dir, {"ZM_DATA_DIR": str(live)}


def test_backup_verify_restore_round_trip(tmp_path: Path, setup: tuple[Path, Path, dict[str, str]]) -> None:
    live, backup_dir, values = setup
    archive = cli.backup_now(values)
    assert archive is not None and archive.is_file()
    assert (archive.stat().st_mode & 0o777) == 0o600
    assert archive.with_name(archive.name + ".sha256").is_file()
    report = backups.verify(archive)
    assert report["state"] == "ok" and report["sidecar"] == "ok"
    assert report["databases"]["files.sqlite3"] == {"user_version": 13, "integrity": "ok"}
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "files/incoming/x.part" not in names and backups.MANIFEST_NAME in names
    restored = tmp_path / "restored"
    cli.restore_backup(archive, restored)
    assert not (restored / backups.MANIFEST_NAME).exists()
    assert _tree(restored) == {k: v for k, v in _tree(live).items() if not k.startswith("files/incoming") and k != backups.DATA_STATUS_FILE}
    db = sqlite3.connect(restored / "files.sqlite3")
    assert db.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 500
    assert db.execute("PRAGMA user_version").fetchone()[0] == 13
    db.close()
    state = backups.read_state(backup_dir)
    assert state is not None and state["state"] == "ok" and state["verified"] is True


def _rewrite(archive: Path, change: object) -> None:
    """Rebuilds the archive with member bytes changed by ``change(name, data)``."""
    entries = []
    with tarfile.open(archive) as tar:
        for m in tar.getmembers():
            data = tar.extractfile(m).read() if m.isfile() else None  # type: ignore[union-attr]
            entries.append((m, data))
    with tarfile.open(archive, "w:gz") as tar:
        for m, data in entries:
            if data is None:
                tar.addfile(m)
                continue
            data = change(m.name, data)  # type: ignore[operator]
            m.size = len(data)
            tar.addfile(m, io.BytesIO(data))


@pytest.mark.parametrize("damage", ["flip_byte", "truncate", "member_changed", "member_removed",
                                    "manifest_removed", "corrupt_database", "newer_schema"])
def test_verify_rejects_every_kind_of_damage(setup: tuple[Path, Path, dict[str, str]], damage: str) -> None:
    _live, _dir, values = setup
    archive = cli.backup_now(values)
    assert archive is not None
    sidecar = archive.with_name(archive.name + ".sha256")
    if damage == "flip_byte":
        raw = bytearray(archive.read_bytes())
        raw[len(raw) // 2] ^= 0xFF
        archive.write_bytes(bytes(raw))  # sidecar kept: whole-file checksum must catch it
    elif damage == "truncate":
        sidecar.unlink()
        archive.write_bytes(archive.read_bytes()[: archive.stat().st_size // 2])
    else:
        sidecar.unlink()  # only the manifest and the database checks can catch these
        if damage == "member_changed":
            _rewrite(archive, lambda n, d: d + b"!" if n == "notes.txt" else d)
        elif damage == "member_removed":
            with tarfile.open(archive) as tar:
                keep = [(m, tar.extractfile(m).read() if m.isfile() else None)  # type: ignore[union-attr]
                        for m in tar.getmembers() if m.name != "notes.txt"]
            with tarfile.open(archive, "w:gz") as tar:
                for m, data in keep:
                    tar.addfile(m, io.BytesIO(data) if data is not None else None)
        elif damage == "manifest_removed":
            with tarfile.open(archive) as tar:
                keep = [(m, tar.extractfile(m).read() if m.isfile() else None)  # type: ignore[union-attr]
                        for m in tar.getmembers() if m.name != backups.MANIFEST_NAME]
            with tarfile.open(archive, "w:gz") as tar:
                for m, data in keep:
                    tar.addfile(m, io.BytesIO(data) if data is not None else None)
        elif damage in ("corrupt_database", "newer_schema"):
            def change(name: str, data: bytes) -> bytes:
                if name == "files.sqlite3":
                    if damage == "newer_schema":
                        tmp = Path(archive.parent / "x.sqlite3")
                        tmp.write_bytes(data)
                        c = sqlite3.connect(tmp)
                        c.execute("PRAGMA user_version=999")
                        c.commit()
                        c.close()
                        data = tmp.read_bytes()
                        tmp.unlink()
                    else:
                        data = data[:100] + b"\0" * 4096 + data[4196:]
                if name == backups.MANIFEST_NAME:  # keep the manifest consistent: only the DB check may fail
                    manifest = json.loads(data)
                    for member in manifest["members"]:
                        if member["path"] == "files.sqlite3":
                            member["size"], member["sha256"] = new_db_size[0], new_db_hash[0]
                    data = json.dumps(manifest).encode()
                return data
            new_db_size: list[int] = [0]
            new_db_hash: list[str] = [""]
            with tarfile.open(archive) as tar:
                db = tar.extractfile("files.sqlite3").read()  # type: ignore[union-attr]
            changed = change("files.sqlite3", db)
            new_db_size[0], new_db_hash[0] = len(changed), hashlib.sha256(changed).hexdigest()
            _rewrite(archive, change)
    with pytest.raises(backups.BackupVerifyError):
        backups.verify(archive)


def test_a_crash_before_the_rename_leaves_no_final_file(setup: tuple[Path, Path, dict[str, str]],
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    live, backup_dir, _values = setup

    def crash(*_a: object, **_k: object) -> None:
        raise OSError("power loss")

    monkeypatch.setattr(backups.os, "replace", crash)
    with backups.lock(backup_dir), pytest.raises(OSError, match="power loss"):
        backups.create(live, backup_dir, version="test")
    assert not list(backup_dir.glob("ziko-media-*.tar.gz"))
    assert not list(backup_dir.glob(".*.partial")) and not list(backup_dir.glob(".staging*"))


def test_leftovers_of_a_crashed_run_are_cleaned(setup: tuple[Path, Path, dict[str, str]]) -> None:
    _live, backup_dir, values = setup
    backup_dir.mkdir()
    (backup_dir / ".ziko-media-x.tar.gz.partial").write_bytes(b"half")
    (backup_dir / ".staging-old").mkdir()
    assert cli.backup_now(values) is not None
    assert not list(backup_dir.glob(".*.partial")) and not list(backup_dir.glob(".staging*"))


def test_a_second_backup_is_refused_while_one_runs(setup: tuple[Path, Path, dict[str, str]]) -> None:
    _live, backup_dir, values = setup
    with backups.lock(backup_dir):
        assert cli.backup_now(values, scheduled=True) is None
    state = backups.read_state(backup_dir)
    assert state is not None and state["state"] == "skipped_locked"
    assert not list(backup_dir.glob("ziko-media-*.tar.gz"))


def test_a_failed_verify_keeps_every_good_backup(setup: tuple[Path, Path, dict[str, str]],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    _live, backup_dir, values = setup
    good = cli.backup_now(values)
    assert good is not None
    monkeypatch.setattr(cli, "BACKUP_KEEP", 1)

    def broken(_archive: Path) -> dict[str, object]:
        raise backups.BackupVerifyError("injected")

    monkeypatch.setattr(backups, "verify", broken)
    os.utime(good, (1, 1))
    good.rename(good.with_name("ziko-media-20000101T000000Z.tar.gz"))
    assert cli.backup_now(values) is None
    assert (backup_dir / "ziko-media-20000101T000000Z.tar.gz").is_file()  # not rotated out
    assert len(list(backup_dir.glob("failed-ziko-media-*.tar.gz"))) == 1
    state = backups.read_state(backup_dir)
    assert state is not None and state["state"] == "failed" and state["stage"] == "verify"


def test_low_disk_space_refuses_to_start(setup: tuple[Path, Path, dict[str, str]],
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    _live, backup_dir, values = setup
    monkeypatch.setattr(backups, "FREE_MARGIN_MB", 10**15)  # far beyond any real disk
    assert cli.backup_now(values) is None
    state = backups.read_state(backup_dir)
    assert state is not None and state["state"] == "failed" and "disk space" in state["error"]
    assert not list(backup_dir.glob("ziko-media-*.tar.gz"))


def test_restore_keeps_the_data_directory_mode(tmp_path: Path, setup: tuple[Path, Path, dict[str, str]]) -> None:
    """B-06: the restored directory was created by root with root's defaults; the service user
    could then lose access to its own data directory. Ownership needs root; the mode is checked."""
    live, _dir, values = setup
    os.chmod(live, 0o750)  # noqa: S103 - deliberately not the 0o700 default, to prove restore keeps it
    archive = cli.backup_now(values)
    assert archive is not None
    cli.restore_backup_over_live_data(values, archive)
    assert (live.stat().st_mode & 0o777) == 0o750


def test_cli_backup_verify_exit_codes(setup: tuple[Path, Path, dict[str, str]],
                                      capsys: pytest.CaptureFixture[str]) -> None:
    _live, _dir, values = setup
    archive = cli.backup_now(values)
    assert archive is not None
    assert cli.cmd_backup_verify(str(archive), as_json=True) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["state"] == "ok"
    assert cli.cmd_backup_verify(archive.name) == 0  # a bare name is looked up in BACKUP_DIR
    assert cli.cmd_backup_verify(None) == 2
    archive.write_bytes(b"not a backup")
    assert cli.cmd_backup_verify(str(archive)) == 1


def test_status_shows_the_last_run(setup: tuple[Path, Path, dict[str, str]],
                                   capsys: pytest.CaptureFixture[str]) -> None:
    from zikomedia import status
    _live, backup_dir, values = setup
    assert cli.backup_now(values) is not None
    capsys.readouterr()
    status.cmd_status({}, backup_dir.parent, backup_dir=backup_dir)
    assert "last run          OK" in capsys.readouterr().out


def test_the_outcome_is_published_for_the_service_and_not_archived(
        setup: tuple[Path, Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch) -> None:
    """1.6.5-c2: the backup dir is root-only, so the outcome is also written into the data dir
    (backup-status.json) for the running service's alert. A failed run keeps last_ok_at."""
    live, _dir, values = setup
    first = cli.backup_now(values)
    assert first is not None
    published = json.loads((live / backups.DATA_STATUS_FILE).read_text(encoding="utf-8"))
    assert published["state"] == "ok" and published["last_ok_at"] == published["at"]
    second = cli.backup_now(values)
    assert second is not None
    with tarfile.open(second) as tar:
        assert backups.DATA_STATUS_FILE not in tar.getnames()
    good = json.loads((live / backups.DATA_STATUS_FILE).read_text(encoding="utf-8"))
    monkeypatch.setattr(backups, "FREE_MARGIN_MB", 10**15)
    assert cli.backup_now(values) is None
    failed = json.loads((live / backups.DATA_STATUS_FILE).read_text(encoding="utf-8"))
    assert failed["state"] == "failed" and failed["last_ok_at"] == good["last_ok_at"]
