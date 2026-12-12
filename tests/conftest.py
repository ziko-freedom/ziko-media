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
    # B-05 stage E (1.6.5): ZM_NO_FORCED_EXIT=1 lets pytest end normally, so the CI "shadow" job
    # can prove the suite exits on its own. Kept until stage G; the default is unchanged.
    if os.environ.get("ZM_NO_FORCED_EXIT") == "1":
        return
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_exit_status)


# B-05 resource measurement + deterministic cleanup lives in tests/zm_resources.py (also loadable
# on its own with ``-p zm_resources``). Importing the hooks here registers them for this suite.
from zm_resources import (  # noqa: E402,F401
    pytest_configure, pytest_runtest_makereport, pytest_runtest_setup, pytest_runtest_teardown,
    pytest_terminal_summary)
