"""B-05 test-resource plugin (1.6.5-a, stages A+B): measure AND close aiosqlite connections.

Loaded by tests/conftest.py, and on its own by tests/test_resource_cleanup.py (``-p zm_resources``)
to prove the cleanup works without conftest.py's os._exit().

Stage A (measurement): every aiosqlite connection opened during the run is recorded with the test
that opened it and the code path that opened it.
Stage B (cleanup): after each test's own teardown, any connection that test left open is CLOSED
here, pass or fail. aiosqlite's worker thread is non-daemon (measured in CI), so an unclosed
connection kept the interpreter alive forever -- B-05. Closing it in teardown makes cleanup
deterministic without editing the 149 test bodies whose close() sits after their assertions.
Stage D: a test that PASSED but left a connection open is reported as an ERROR at teardown
(pytest's normal "ERROR at teardown of ..."). A test that FAILED and left one open is only
recorded: the leak is a consequence of its failure, which is already reported.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

_LEAK: dict[str, Any] = {"enabled": False, "current": "<collection>", "conns": {}, "leaks": [],
                         "opened": 0, "closed": 0, "closed_by_cleanup": 0, "cleanup_failed": 0,
                         "untracked": 0, "errors": 0, "baseline_threads": set(), "outcome": {},
                         "daemon": set(), "fail_teardown": {}}


def _target(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    raw = str(args[0] if args else kwargs.get("database", "?"))
    raw = raw.removeprefix("file:").split("?", 1)[0]
    return raw.replace("\\", "/").rsplit("/", 1)[-1] or raw


def _site() -> str:
    import traceback
    frames = []
    for frame in reversed(traceback.extract_stack()[:-2]):
        path = frame.filename.replace("\\", "/")
        if path.endswith(("/tests/conftest.py", "/tests/zm_resources.py")):
            continue
        for marker in ("/zikomedia/", "/tests/"):
            if marker in path:
                frames.append(f"{marker.strip('/')}/{path.split(marker, 1)[1]}:{frame.lineno} {frame.name}")
                break
        if len(frames) == 2 or (frames and "/tests/" in path):
            break
    return " <- ".join(frames) or "?"


def pytest_configure(config: Any) -> None:
    import threading
    _LEAK["baseline_threads"] = {t.ident for t in threading.enumerate()}
    try:
        import aiosqlite
    except ImportError:
        return
    original_connect = aiosqlite.connect
    original_close = aiosqlite.Connection.close

    def connect(*args: Any, **kwargs: Any) -> Any:
        conn = original_connect(*args, **kwargs)
        try:
            if isinstance(conn, aiosqlite.Connection):
                _LEAK["opened"] += 1
                _LEAK["conns"][id(conn)] = {"conn": conn, "test": _LEAK["current"], "closed": False,
                                            "target": _target(args, kwargs), "site": _site()}
            else:
                _LEAK["untracked"] += 1
        except Exception:  # noqa: BLE001 - measurement must never break a test
            _LEAK["errors"] += 1
        return conn

    async def close(self: Any) -> None:
        await original_close(self)
        entry = _LEAK["conns"].get(id(self))
        if entry is not None and not entry["closed"]:
            entry["closed"] = True
            _LEAK["closed"] += 1

    connect.zm_leak_state = _LEAK  # type: ignore[attr-defined]  # read by test_leak_measurement.py
    aiosqlite.connect = connect
    aiosqlite.Connection.close = close
    _LEAK["enabled"] = True


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_setup(item: Any) -> Any:
    _LEAK["current"] = item.nodeid
    yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: Any, call: Any) -> Any:
    outcome = yield
    report = outcome.get_result()
    if report.when == "teardown":
        leaked = _LEAK["fail_teardown"].pop(item.nodeid, None)
        if leaked and report.passed:
            report.outcome = "failed"
            report.longrepr = (f"B-05: this test passed but left {len(leaked)} aiosqlite connection(s) "
                               "open (closed by the test plugin now). Close them in the test or a "
                               "fixture. Opened at: " + "; ".join(leaked))
    if report.when == "call" or report.outcome != "passed":
        _LEAK["outcome"][item.nodeid] = report.outcome


def _force_close(conn: Any) -> bool:
    """Closes a connection a test left open, on a fresh event loop (the test's own loop is gone
    by now). Bounded, so a broken connection can never hang the run here instead."""
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(asyncio.wait_for(conn.close(), 10))
        return True
    except Exception:  # noqa: BLE001 - reported as cleanup_failed, never raised into pytest
        return False
    finally:
        loop.close()


def _sweep(only_test: str | None) -> None:
    import threading
    for key, entry in list(_LEAK["conns"].items()):
        if only_test is not None and entry["test"] != only_test:
            continue
        thread = entry["conn"] if isinstance(entry["conn"], threading.Thread) else getattr(entry["conn"], "_thread", None)
        if isinstance(thread, threading.Thread):
            _LEAK["daemon"].add(str(thread.daemon))
        if not entry["closed"]:
            cleaned = _force_close(entry["conn"])
            _LEAK["closed_by_cleanup" if cleaned else "cleanup_failed"] += 1
            if only_test is not None and _LEAK["outcome"].get(entry["test"]) == "passed":
                _LEAK["fail_teardown"].setdefault(entry["test"], []).append(f"{entry['target']} ({entry['site']})")
            _LEAK["leaks"].append({"test": entry["test"], "outcome": _LEAK["outcome"].get(entry["test"], "n/a"),
                                   "target": entry["target"], "site": entry["site"], "cleaned": cleaned})
        del _LEAK["conns"][key]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item: Any, nextitem: Any) -> Any:
    yield  # the test's own fixtures (and its own close() calls, if reached) run first
    try:
        _sweep(item.nodeid)
    except Exception:  # noqa: BLE001
        _LEAK["errors"] += 1
    _LEAK["current"] = "<between tests>"


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: Any) -> None:
    import json
    import os
    import threading
    write = terminalreporter.write_line
    terminalreporter.write_sep("=", "B-05 test resources (leaks closed; a passing test that leaks errors)")
    if not _LEAK["enabled"]:
        write("ZM-LEAK disabled: aiosqlite is not installed")
        return
    try:
        _sweep(None)
        new_threads = [{"name": t.name, "type": f"{type(t).__module__}.{type(t).__name__}"}
                       for t in threading.enumerate()
                       if t.ident not in _LEAK["baseline_threads"] and not t.daemon]
        leaks = _LEAK["leaks"]
        by_outcome: dict[str, int] = {}
        for leak in leaks:
            by_outcome[leak["outcome"]] = by_outcome.get(leak["outcome"], 0) + 1
        summary = {"opened": _LEAK["opened"], "closed": _LEAK["closed"], "leaked": len(leaks),
                   "leaked_by_outcome": by_outcome, "closed_by_cleanup": _LEAK["closed_by_cleanup"],
                   "cleanup_failed": _LEAK["cleanup_failed"], "untracked": _LEAK["untracked"],
                   "measurement_errors": _LEAK["errors"], "new_non_daemon_threads": len(new_threads),
                   "aiosqlite_thread_daemon": sorted(_LEAK["daemon"]) or ["unknown"]}
        write("ZM-LEAK summary " + json.dumps(summary, sort_keys=True))
        for leak in leaks[:300]:
            write(f"ZM-LEAK leak outcome={leak['outcome']} cleaned={leak['cleaned']} test={leak['test']} "
                  f"target={leak['target']} site={leak['site']}")
        for thread in new_threads:
            write(f"ZM-LEAK thread name={thread['name']} type={thread['type']}")
        path = os.environ.get("ZM_LEAK_REPORT")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"summary": summary, "leaks": leaks, "threads": new_threads}, fh, indent=1)
    except Exception as exc:  # noqa: BLE001
        write(f"ZM-LEAK measurement failed: {exc!r}")
