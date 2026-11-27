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
            returning = str(getattr(method, "__returning__", bool))
            if "Message" in returning and "Union" not in returning and "bool" not in returning:
                return Message(message_id=5000 + len(self.calls), date=1795700000,
                               chat=Chat(id=1, type="private"),
                               from_user=User(id=999_000_001, is_bot=True, first_name="bot"), text="stub")
            return True

    return RecordingSession()
