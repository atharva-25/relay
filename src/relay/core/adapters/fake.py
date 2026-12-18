"""Scripted adapter for tests: no processes, predictable replies."""

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from relay.core.adapters.base import ModelInfo, ProviderUnavailable
from relay.core.events import AgentEvent, AssistantMessage, Done, Error, Provider, SessionStarted

# A reply script: events to emit, with floats meaning "pause this many seconds".
Script = Callable[[str], list[AgentEvent | float]]


def echo_script(provider: Provider) -> Script:
    def script(prompt: str) -> list[AgentEvent | float]:
        last_line = prompt.strip().splitlines()[-1] if prompt.strip() else ""
        return [AssistantMessage(text=f"{provider} answered: {last_line}"), Done()]

    return script


class FakeSession:
    def __init__(self, adapter: "FakeAdapter", *, model: str | None, native_id: str | None) -> None:
        self.provider = adapter.provider
        self.native_id = native_id
        self.model = model
        self.prompts: list[str] = []
        self.interrupted = False
        self.closed = False
        self._adapter = adapter

    async def send(self, text: str) -> AsyncIterator[AgentEvent]:
        self.prompts.append(text)
        self.interrupted = False
        if self.native_id is not None and self.native_id not in self._adapter.known_ids:
            yield Error(kind="process", message=f"No {self.provider} session {self.native_id}")
            return
        if self.native_id is None:
            self.native_id = self._adapter.new_native_id()
            yield SessionStarted(provider=self.provider, native_id=self.native_id, model=self.model)
        for step in self._adapter.script(text):
            if self.interrupted:
                yield Done()
                return
            if isinstance(step, float):
                await asyncio.sleep(step)
                continue
            yield step

    async def interrupt(self) -> None:
        self.interrupted = True

    async def set_model(self, model: str) -> None:
        self.model = model

    async def close(self) -> None:
        self.closed = True


class FakeAdapter:
    def __init__(
        self,
        provider: Provider,
        *,
        script: Script | None = None,
        models: list[ModelInfo] | None = None,
    ) -> None:
        self.provider = provider
        self.script = script or echo_script(provider)
        self.models = models or [ModelInfo(id=f"{provider}-model", name=f"{provider} model")]
        self.sessions: list[FakeSession] = []
        # Native ids this provider "remembers"; resuming any other id fails.
        self.known_ids: set[str] = set()
        self.closed = False
        # Set to make list_models fail like an unreachable provider.
        self.unavailable: str | None = None

    async def open(self, *, cwd: Path, model: str | None, resume_id: str | None) -> FakeSession:
        session = FakeSession(self, model=model, native_id=resume_id)
        self.sessions.append(session)
        return session

    async def list_models(self) -> list[ModelInfo]:
        if self.unavailable is not None:
            raise ProviderUnavailable(self.unavailable)
        return self.models

    async def close(self) -> None:
        self.closed = True

    def new_native_id(self) -> str:
        native_id = f"{self.provider}-session-{len(self.known_ids) + 1}"
        self.known_ids.add(native_id)
        return native_id

    def forget_sessions(self) -> None:
        """Simulate the provider losing its sessions (e.g. deleted from disk)."""
        self.known_ids.clear()
