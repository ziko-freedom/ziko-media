"""Backups for ZIKO Media (1.6.5-c): atomic, self-describing, verifiable, locked, bounded.

Plan: docs/PLAN-1.6.5.md section 4. A successful ``tar`` is not proof that a backup can be
restored, so every archive carries a manifest (path, size, sha256 of every file it contains,
plus the schema and ``PRAGMA integrity_check`` result of every database snapshot), and
``verify()`` re-checks all of it from the archive alone. Only stdlib; ASCII-only (SSH terminals).

Archive layout: the data directory's files at their relative paths, the databases as consistent
SQLite snapshots (backup API, WAL-safe), and MANIFEST_NAME at the top. Written to a hidden
``.<name>.partial`` file, fsynced, then renamed: a crash or power loss never leaves a file with
the final name that is incomplete. A sibling ``<name>.sha256`` (sha256sum format) covers the
archive as a whole.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MANIFEST_NAME = ".ziko-backup-manifest.json"
MANIFEST_FORMAT = 1
STATE_FILE = "last-backup.json"
# Copy of the last outcome INSIDE the data dir, readable by the service user (the backup dir is
# root-only), so the running service can alert admins about a failed or stale backup.
DATA_STATUS_FILE = "backup-status.json"
LOCK_FILE = ".lock"
FREE_MARGIN_MB = 1024  # free space that must remain on the backup disk after the worst case
CHUNK = 1024 * 1024
# Never archived (paths relative to the data dir): the local Bot API's own cache (large,
# re-creatable) and half-received uploads (backend.LocalBackend.incoming).
EXCLUDE_DIRS = frozenset({"bot-api", "files/incoming"})


def _excluded(rel: Path) -> bool:
    return rel.as_posix() in EXCLUDE_DIRS


class BackupError(RuntimeError):
    """A backup could not be created; nothing with a final name was left behind."""


class BackupLocked(BackupError):
    """Another backup, pre-update backup or verify is already running."""


class BackupVerifyError(RuntimeError):
    """The archive is incomplete, altered, unreadable or inconsistent with its manifest."""


@contextlib.contextmanager
def lock(backup_dir: Path) -> Iterator[None]:
    """Exclusive, non-blocking lock shared by every writer of the backup directory."""
    import fcntl
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(backup_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupLocked("another backup is already running") from exc
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _HashingReader:
    """File object for tarfile.addfile() that hashes exactly the bytes it hands out, so the
    manifest describes what is IN the archive even if the source changes meanwhile."""

    def __init__(self, fh: Any) -> None:
        self._fh = fh
        self.digest = hashlib.sha256()
        self.read_bytes = 0

    def read(self, size: int = -1) -> bytes:
        data = self._fh.read(size)
        self.digest.update(data)
        self.read_bytes += len(data)
        return data


def _source_dirs(source: Path) -> Iterator[tuple[Path, str]]:
    """Every subdirectory (archived as its own entry, so a restore keeps owner and mode)."""
    for root, dirs, _files in os.walk(source, followlinks=False):
        rel_root = Path(root).relative_to(source)
        dirs[:] = sorted(d for d in dirs if not _excluded(rel_root / d))
        for name in dirs:
            path = Path(root) / name
            if not path.is_symlink():
                yield path, str(rel_root / name) if rel_root != Path(".") else name


def _source_files(source: Path) -> Iterator[tuple[Path, str]]:
    """(path, archive name) of every regular file to archive, databases and their WAL excluded."""
    for root, dirs, files in os.walk(source, followlinks=False):
        rel_root = Path(root).relative_to(source)
        dirs[:] = sorted(d for d in dirs if not _excluded(rel_root / d))
        for name in sorted(files):
            path = Path(root) / name
            if not path.is_file() or path.is_symlink():
                continue  # sockets, symlinks etc. are never part of a backup
            arcname = str(rel_root / name) if rel_root != Path(".") else name
            if rel_root == Path(".") and (name.endswith(".sqlite3") or name.endswith(("-wal", "-shm"))):
                continue  # taken as consistent snapshots instead
            if name == MANIFEST_NAME or (rel_root == Path(".") and name == DATA_STATUS_FILE):
                continue
            yield path, arcname


def estimate_bytes(source: Path) -> int:
    total = 0
    for path, _arc in _source_files(source):
        with contextlib.suppress(OSError):
            total += path.stat().st_size
    for db in source.glob("*.sqlite3"):
        with contextlib.suppress(OSError):
            total += db.stat().st_size
    return total


def check_disk(source: Path, backup_dir: Path, *, margin_mb: int | None = None) -> None:
    """Refuses to start when the worst case (no compression at all) would not leave
    ``margin_mb`` free -- a backup must never be the thing that fills the disk."""
    margin_mb = FREE_MARGIN_MB if margin_mb is None else margin_mb
    needed = estimate_bytes(source)
    free = shutil.disk_usage(backup_dir).free
    if free < needed + margin_mb * 1024 * 1024:
        raise BackupError(f"not enough free disk space for a backup: {free // 2**20} MB free, "
                          f"about {needed // 2**20} MB needed plus a {margin_mb} MB margin")


def _snapshot(db: Path, dest: Path) -> dict[str, Any]:
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
            # A self-contained single file: a WAL-mode snapshot could not be opened read-only
            # later (it would need -wal/-shm files that are not in the archive).
            dst.execute("PRAGMA journal_mode=DELETE")
            integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
            version = int(dst.execute("PRAGMA user_version").fetchone()[0])
        finally:
            dst.close()
    finally:
        src.close()
    if integrity != "ok":
        raise BackupError(f"{db.name} failed PRAGMA integrity_check: {str(integrity)[:200]}")
    return {"user_version": version, "integrity": "ok"}


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_sidecar(archive: Path, digest: str) -> Path:
    sidecar = archive.with_name(archive.name + ".sha256")
    tmp = sidecar.with_name(f".{sidecar.name}.partial")
    tmp.write_text(f"{digest}  {archive.name}\n", encoding="ascii")
    os.chmod(tmp, 0o600)
    os.replace(tmp, sidecar)
    return sidecar


def clean_leftovers(backup_dir: Path) -> int:
    """Removes partial archives and staging directories of a crashed earlier run. Call only
    while holding lock()."""
    removed = 0
    for leftover in list(backup_dir.glob(".*.partial")) + list(backup_dir.glob(".staging*")):
        with contextlib.suppress(OSError):
            if leftover.is_dir():
                shutil.rmtree(leftover)
            else:
                leftover.unlink()
            removed += 1
    return removed


def create(source: Path, backup_dir: Path, *, version: str, now: datetime | None = None) -> Path:
    """Creates ``ziko-media-<UTC>.tar.gz`` atomically. Call only while holding lock()."""
    if not source.is_dir():
        raise BackupError(f"{source} does not exist")
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    clean_leftovers(backup_dir)
    check_disk(source, backup_dir)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    target = backup_dir / f"ziko-media-{stamp}.tar.gz"
    partial = backup_dir / f".{target.name}.partial"
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=backup_dir))
    members: list[dict[str, Any]] = []
    databases: dict[str, Any] = {}
    try:
        for db in sorted(source.glob("*.sqlite3")):
            databases[db.name] = _snapshot(db, staging / db.name)
        with tarfile.open(partial, "w:gz") as tar:
            for path, arcname in _source_dirs(source):
                tar.add(path, arcname=arcname, recursive=False)
            for path, arcname in _source_files(source):
                _add_file(tar, path, arcname, members)
            for snap in sorted(staging.iterdir()):
                _add_file(tar, snap, snap.name, members)
            manifest = {"format": MANIFEST_FORMAT, "app_version": version,
                        "created_at": stamp, "members": members, "databases": databases}
            data = json.dumps(manifest, sort_keys=True, indent=1).encode()
            info = tarfile.TarInfo(MANIFEST_NAME)
            info.size, info.mode, info.mtime = len(data), 0o600, int(time.time())
            tar.addfile(info, io.BytesIO(data))
        os.chmod(partial, 0o600)
        with open(partial, "rb") as fh:
            os.fsync(fh.fileno())
        digest = _sha256_file(partial)
        os.replace(partial, target)
        _fsync_dir(backup_dir)
        write_sidecar(target, digest)
        _fsync_dir(backup_dir)
    except BaseException:
        with contextlib.suppress(OSError):
            partial.unlink()
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return target


def _add_file(tar: tarfile.TarFile, path: Path, arcname: str, members: list[dict[str, Any]]) -> None:
    with open(path, "rb") as fh:
        info = tar.gettarinfo(arcname=arcname, fileobj=fh)
        reader = _HashingReader(fh)
        tar.addfile(info, reader)  # type: ignore[arg-type]
    if reader.read_bytes != info.size:
        raise BackupError(f"{arcname} changed size while it was being archived")
    members.append({"path": arcname, "size": info.size, "sha256": reader.digest.hexdigest()})


def _safe_name(name: str) -> bool:
    parts = Path(name).parts
    return bool(parts) and not name.startswith("/") and ".." not in parts


def verify(archive: Path) -> dict[str, Any]:
    """Re-checks an archive from scratch; read-only (database snapshots are checked inside a
    private temporary directory). Returns a summary or raises BackupVerifyError."""
    from zikomedia.migrations import LATEST
    if not archive.is_file():
        raise BackupVerifyError(f"backup not found: {archive}")
    report: dict[str, Any] = {"archive": archive.name, "size": archive.stat().st_size,
                              "sidecar": "absent"}
    sidecar = archive.with_name(archive.name + ".sha256")
    if sidecar.is_file():
        expected = sidecar.read_text(encoding="ascii", errors="replace").split()[:1]
        if not expected or expected[0] != _sha256_file(archive):
            raise BackupVerifyError("archive sha256 does not match its .sha256 file")
        report["sidecar"] = "ok"
    seen: dict[str, tuple[int, str]] = {}
    manifest: dict[str, Any] | None = None
    with tempfile.TemporaryDirectory(prefix="ziko-verify-") as tmp:
        try:
            with tarfile.open(archive, "r:gz") as tar:
                for member in tar:
                    if not _safe_name(member.name):
                        raise BackupVerifyError(f"unsafe member name: {member.name}")
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise BackupVerifyError(f"unexpected non-regular member: {member.name}")
                    fh = tar.extractfile(member)
                    assert fh is not None
                    if member.name == MANIFEST_NAME:
                        manifest = json.loads(fh.read(16 * 1024 * 1024))
                        continue
                    digest = hashlib.sha256()
                    keep = member.name.endswith(".sqlite3") and "/" not in member.name
                    out = open(Path(tmp) / member.name, "wb") if keep else None
                    try:
                        for chunk in iter(lambda fh=fh: fh.read(CHUNK), b""):
                            digest.update(chunk)
                            if out is not None:
                                out.write(chunk)
                    finally:
                        if out is not None:
                            out.close()
                    if member.name in seen:
                        raise BackupVerifyError(f"duplicate member: {member.name}")
                    seen[member.name] = (member.size, digest.hexdigest())
        except (tarfile.TarError, OSError, EOFError, json.JSONDecodeError) as exc:
            raise BackupVerifyError(f"archive is unreadable or truncated: {type(exc).__name__}") from exc
        if manifest is None:
            raise BackupVerifyError("no manifest (archive made before 1.6.5, or altered)")
        if manifest.get("format") != MANIFEST_FORMAT:
            raise BackupVerifyError(f"unknown manifest format {manifest.get('format')!r}")
        listed = {m["path"]: (int(m["size"]), m["sha256"]) for m in manifest.get("members", [])}
        if set(listed) != set(seen):
            missing, extra = sorted(set(listed) - set(seen)), sorted(set(seen) - set(listed))
            raise BackupVerifyError(f"archive and manifest disagree: missing={missing[:5]} extra={extra[:5]}")
        for name, value in seen.items():
            if listed[name] != value:
                raise BackupVerifyError(f"{name} does not match the manifest")
        dbs: dict[str, Any] = {}
        for name in manifest.get("databases", {}):
            path = Path(tmp) / name
            if not path.is_file():
                raise BackupVerifyError(f"database {name} listed but not in the archive")
            conn = None
            try:
                conn = sqlite3.connect(path)  # our private temporary copy, never the live database
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            except sqlite3.Error as exc:
                raise BackupVerifyError(f"database {name} cannot be opened: {type(exc).__name__}") from exc
            finally:
                if conn is not None:
                    conn.close()
            if integrity != "ok":
                raise BackupVerifyError(f"database {name} failed integrity_check")
            if name == "files.sqlite3" and version > LATEST:
                raise BackupVerifyError(f"files.sqlite3 schema v{version} is newer than this release (v{LATEST})")
            dbs[name] = {"user_version": version, "integrity": "ok"}
    report.update(state="ok", files=len(seen), databases=dbs, app_version=manifest.get("app_version"),
                  created_at=manifest.get("created_at"))
    return report


def rotate(backup_dir: Path, keep: int) -> list[str]:
    """Keeps the newest ``keep`` regular archives (with their .sha256). Never touches
    pre-update-*, failed-* or *.enc files -- encrypted exports are the operator's to delete."""
    regular = sorted(p for p in backup_dir.glob("ziko-media-*.tar.gz") if p.is_file())
    removed: list[str] = []
    for old in regular[:-keep] if keep > 0 else []:
        for path in (old, old.with_name(old.name + ".sha256")):
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
        removed.append(old.name)
    return removed


def write_state(backup_dir: Path, **state: Any) -> dict[str, Any]:
    """Records the outcome of the last run (no file names of users, no secrets). Carries
    ``last_ok_at`` (time of the last verified backup) forward across failed runs."""
    state.setdefault("at", datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    previous = read_state(backup_dir) or {}
    state["last_ok_at"] = state["at"] if state.get("state") == "ok" else previous.get("last_ok_at")
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = backup_dir / STATE_FILE
    tmp = path.with_name(f".{path.name}.partial")
    tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return state


def publish_status(data_dir: Path, state: dict[str, Any]) -> None:
    """Best effort: copies the outcome into the data dir for the running service (owned by the
    data dir's owner, 0640). A failure here never fails the backup itself."""
    keep = {k: state.get(k) for k in ("state", "at", "last_ok_at", "stage", "scheduled")}
    path = data_dir / DATA_STATUS_FILE
    tmp = path.with_name(f".{path.name}.partial")
    try:
        tmp.write_text(json.dumps(keep, sort_keys=True), encoding="utf-8")
        os.chmod(tmp, 0o640)
        st = data_dir.stat()
        with contextlib.suppress(PermissionError):
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()


def read_state(backup_dir: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((backup_dir / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
