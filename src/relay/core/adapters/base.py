from collections.abc import AsyncIterator
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel

from relay.core.events import AgentEvent, Provider


class ProviderUnavailable(Exception):
    """The provider couldn't be reached (not installed, not logged in, crashed)."""


class ModelInfo(BaseModel):
    id: str
    name: str
    description: str = ""


class ProviderSession(Protocol):
    provider: Provider
    native_id: str | None  # Claude session_id / Codex thread_id

    def send(self, text: str) -> AsyncIterator[AgentEvent]: ...
    async def interrupt(self) -> None: ...
    async def set_model(self, model: str) -> None: ...
    async def close(self) -> None: ...


class Adapter(Protocol):
    provider: Provider

    async def open(
        self, *, cwd: Path, model: str | None, resume_id: str | None
    ) -> ProviderSession: ...
    async def list_models(self) -> list[ModelInfo]: ...
    async def close(self) -> None: ...
