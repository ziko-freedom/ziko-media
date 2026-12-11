"""Shared fixtures: an aiogram session that records API calls and never touches the network."""
from __future__ import annotations

from typing import Any


def _build_recording_session() -> Any:
    from aiogram.client.session.base import BaseSession
    from aiogram.types import Chat, Message, User

    class RecordingSession(BaseSession):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def close(self) -> None:
            return None

        async def stream_content(self, *args: Any, **kwargs: Any):  # pragma: no cover
            if False:
                yield b""

        async def make_request(self, bot: Any, method: Any, timeout: Any = None) -> Any:
            self.calls.append((type(method).__name__, method.model_dump(exclude_none=True)))
            if type(method).__name__ == "GetMe":
                # A real bot identity (bot.me() is used for t.me links), not the generic True.
                me_type = getattr(method, "__returning__", User)
                try:
                    return me_type(id=999_000_001, is_bot=True, first_name="bot", username="test_bot")
                except Exception:
                    return User(id=999_000_001, is_bot=True, first_name="bot", username="test_bot")
            returning = str(getattr(method, "__returning__", bool))
            if "Message" in returning and "Union" not in returning and "bool" not in returning:
                return Message(message_id=5000 + len(self.calls), date=1795700000,
                               chat=Chat(id=1, type="private"),
                               from_user=User(id=999_000_001, is_bot=True, first_name="bot"), text="stub")
            return True

    return RecordingSession()


# A failed test can leave an aiosqlite thread alive, so Python never exits after reporting.
_exit_status = 0


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    global _exit_status
    _exit_status = int(exitstatus)


def pytest_unconfigure(config: Any) -> None:
    import os
    import sys
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_exit_status)


# ----------------------------------------------------------- B-05 measurement (1.6.5-a, stage A)
# MEASUREMENT ONLY: this never fails, skips or changes a test, and os._exit() above stays as is.
# Every aiosqlite connection opened during the run is recorded with the test that opened it and
# the code path that opened it; a connection still open after its test's teardown is a leak. The
# criterion is "a connection object we saw opened and never saw closed", not a thread count, so
# unrelated threads (asyncio executors, aiohttp) cannot cause false positives. The report is
# printed at the end of the run (lines prefixed "ZM-LEAK"), and written as JSON when
# ZM_LEAK_REPORT=<path> is set.
import pytest  # noqa: E402

_LEAK: dict[str, Any] = {"enabled": False, "current": "<collection>", "conns": {}, "leaks": [],
                         "opened": 0, "closed": 0, "untracked": 0, "errors": 0,
                         "baseline_threads": set(), "outcome": {}, "daemon": set()}


def _target(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    raw = str(args[0] if args else kwargs.get("database", "?"))
    raw = raw.removeprefix("file:").split("?", 1)[0]
    return raw.replace("\\", "/").rsplit("/", 1)[-1] or raw


def _site() -> str:
    import traceback
    frames = []
    for frame in reversed(traceback.extract_stack()[:-2]):
        path = frame.filename.replace("\\", "/")
        if path.endswith("/tests/conftest.py"):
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
    if report.when == "call" or report.outcome != "passed":
        _LEAK["outcome"][item.nodeid] = report.outcome


def _sweep(only_test: str | None) -> None:
    import threading
    for key, entry in list(_LEAK["conns"].items()):
        if only_test is not None and entry["test"] != only_test:
            continue
        thread = entry["conn"] if isinstance(entry["conn"], threading.Thread) else getattr(entry["conn"], "_thread", None)
        if isinstance(thread, threading.Thread):
            _LEAK["daemon"].add(str(thread.daemon))
        if not entry["closed"]:
            _LEAK["leaks"].append({"test": entry["test"], "outcome": _LEAK["outcome"].get(entry["test"], "n/a"),
                                   "target": entry["target"], "site": entry["site"]})
        del _LEAK["conns"][key]  # reported once; drops our reference to closed connections


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item: Any, nextitem: Any) -> Any:
    yield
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
    terminalreporter.write_sep("=", "B-05 leak measurement (report only, nothing fails)")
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
                   "leaked_by_outcome": by_outcome, "untracked": _LEAK["untracked"],
                   "measurement_errors": _LEAK["errors"], "new_non_daemon_threads": len(new_threads),
                   "aiosqlite_thread_daemon": sorted(_LEAK["daemon"]) or ["unknown"]}
        write("ZM-LEAK summary " + json.dumps(summary, sort_keys=True))
        for leak in leaks[:300]:
            write(f"ZM-LEAK leak outcome={leak['outcome']} test={leak['test']} "
                  f"target={leak['target']} site={leak['site']}")
        if len(leaks) > 300:
            write(f"ZM-LEAK ... {len(leaks) - 300} more (set ZM_LEAK_REPORT for the full list)")
        for thread in new_threads:
            write(f"ZM-LEAK thread name={thread['name']} type={thread['type']}")
        path = os.environ.get("ZM_LEAK_REPORT")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"summary": summary, "leaks": leaks, "threads": new_threads}, fh, indent=1)
    except Exception as exc:  # noqa: BLE001 - a broken measurement is reported, never fatal
        write(f"ZM-LEAK measurement failed: {exc!r}")
