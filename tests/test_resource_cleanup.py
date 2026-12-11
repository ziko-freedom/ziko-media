"""B-05 canary: a FAILING test that leaves a store open must still end the pytest process on its
own -- with the zm_resources cleanup and WITHOUT conftest.py's os._exit(). A control run without
the plugin shows the canary can actually detect the hang (aiosqlite's worker is non-daemon)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")
ROOT = Path(__file__).resolve().parents[1]
CANARY = """
from zikomedia.store import FileStore


async def test_fails_with_an_open_store(tmp_path):
    store = FileStore(tmp_path / "canary.sqlite3")
    await store.initialize()
    assert False, "intentional failure; the store is never closed by this test"
"""


def run_canary(tmp_path: Path, *, plugin: bool, timeout: float) -> subprocess.CompletedProcess[str]:
    (tmp_path / "test_canary.py").write_text(CANARY, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "tests")])}
    args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "asyncio_mode=auto",
            "--rootdir", str(tmp_path), str(tmp_path / "test_canary.py")]
    if plugin:
        args[3:3] = ["-p", "zm_resources"]
    return subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=timeout,
                          check=False)


def test_a_failed_test_with_an_open_store_still_exits_on_its_own(tmp_path: Path) -> None:
    result = run_canary(tmp_path, plugin=True, timeout=60)
    out = result.stdout + result.stderr
    assert result.returncode == 1, out[-2000:]
    assert "1 failed" in out, out[-2000:]
    assert '"closed_by_cleanup": 2' in out and '"cleanup_failed": 0' in out, out[-2000:]  # write + read conn
    assert '"new_non_daemon_threads": 0' in out, out[-2000:]


def test_control_without_cleanup_the_same_canary_hangs(tmp_path: Path) -> None:
    """Proves the canary above is meaningful: same file, no cleanup plugin -> the interpreter
    cannot exit. If this ever stops hanging, aiosqlite changed and B-05 must be re-evaluated."""
    with pytest.raises(subprocess.TimeoutExpired):
        run_canary(tmp_path, plugin=False, timeout=20)
