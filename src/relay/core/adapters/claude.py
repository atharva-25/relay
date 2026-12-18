import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import claude_agent_sdk as sdk

from relay.core.adapters.base import ModelInfo, ProviderUnavailable
from relay.core.events import (
    AgentEvent,
    AssistantMessage,
    Done,
    Error,
    ErrorKind,
    Provider,
    SessionStarted,
    TextDelta,
    TokenCount,
    ToolCall,
    ToolResult,
)

log = logging.getLogger(__name__)

# The SDK starts Claude Code with os.environ merged under options.env, so these
# can only be blanked, not removed. Claude Code treats an empty value as unset
# and falls back to the Claude Code login.
LOGIN_ONLY_ENV = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}

TOOL_SUMMARY_KEYS = {
    "Bash": "command",
    "Read": "file_path",
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
    "Glob": "pattern",
    "Grep": "pattern",
    "WebFetch": "url",
    "WebSearch": "query",
    "Task": "description",
    "Agent": "description",
}
SUMMARY_LIMIT = 120
CONTEXT_USAGE_TIMEOUT_S = 5.0
EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

ASSISTANT_ERROR_KINDS: dict[str, ErrorKind] = {
    "authentication_failed": "auth",
    "rate_limit": "rate_limit",
}


def build_options(
    *, cwd: Path | None, model: str | None, resume_id: str | None
) -> sdk.ClaudeAgentOptions:
    return sdk.ClaudeAgentOptions(
        cwd=cwd,
        model=model,
        resume=resume_id,
        # Without a preset the SDK starts Claude Code with an empty system prompt.
        system_prompt={"type": "preset", "preset": "claude_code"},
        # acceptEdits auto-approves file edits inside cwd; Bash needs its own allow rule.
        permission_mode="acceptEdits",
        allowed_tools=["Bash"],
        include_partial_messages=True,
        env=dict(LOGIN_ONLY_ENV),
    )


def token_count(usage: dict[str, Any] | None) -> TokenCount | None:
    """A result's usage, which sums the turn's requests (see the recorded fixtures)."""
    if not usage:
        return None
    counts = {key: value for key, value in usage.items() if isinstance(value, int)}
    cached = counts.get("cache_read_input_tokens", 0)
    written = counts.get("cache_creation_input_tokens", 0)
    return TokenCount(
        input=counts.get("input_tokens", 0) + written + cached,
        cached_input=cached,
        output=counts.get("output_tokens", 0),
    )


def limits_used(windows: object) -> dict[str, float] | None:
    """{"five_hour": {"utilization": 0.42, ...}} → {"five_hour": 42.0}."""
    if not isinstance(windows, dict):
        return None
    used = {
        name: round(window["utilization"] * 100, 1)
        for name, window in windows.items()
        if isinstance(window, dict) and isinstance(window.get("utilization"), int | float)
    }
    return used or None


def summarize_tool(name: str, tool_input: dict[str, Any]) -> str:
    key = TOOL_SUMMARY_KEYS.get(name)
    value = tool_input.get(key) if key else None
    if not isinstance(value, str) or not value.strip():
        return name
    first_line = value.strip().splitlines()[0]
    return f"{name} {first_line}"[:SUMMARY_LIMIT]


def edited_paths(name: str, tool_input: dict[str, Any]) -> list[str]:
    if name not in EDIT_TOOLS:
        return []
    path = tool_input.get(TOOL_SUMMARY_KEYS[name])
    return [path] if isinstance(path, str) and path else []


def read_paths(name: str, tool_input: dict[str, Any]) -> list[str]:
    path = tool_input.get("file_path")
    return [path] if name == "Read" and isinstance(path, str) and path else []


def tool_output_text(content: str | list[dict[str, Any]] | None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "\n".join(
        part["text"] for part in content if part.get("type") == "text" and "text" in part
    )


def error_kind_for_status(status: int | None) -> ErrorKind:
    if status == 429:
        return "rate_limit"
    if status in (401, 403):
        return "auth"
    return "other"


def parse_models(raw: object) -> list[ModelInfo]:
    if not isinstance(raw, list):
        return []
    return [
        ModelInfo(
            id=item["value"],
            name=str(item.get("displayName") or item["value"]),
            description=str(item.get("description") or ""),
        )
        for item in raw
        if isinstance(item, dict) and isinstance(item.get("value"), str)
    ]


class TurnMapper:
    """Maps the SDK messages of one turn to AgentEvents."""

    def __init__(self) -> None:
        self.finished = False
        self._error_kinds: set[ErrorKind] = set()
        self._limits_used: dict[str, float] | None = None

    def map(self, message: sdk.Message) -> list[AgentEvent]:
        events: list[AgentEvent] = []
        for event in self._map(message):
            # A usage limit can be reported by a rate-limit event, an assistant
            # error and the result at once; show it once.
            if isinstance(event, Error):
                if event.kind in self._error_kinds:
                    continue
                self._error_kinds.add(event.kind)
            events.append(event)
        return events

    def finish(self) -> list[AgentEvent]:
        """Events for the end of the message stream."""
        if self.finished:
            return []
        return [Error(kind="process", message="Claude Code stopped before finishing the turn.")]

    def _map(self, message: sdk.Message) -> list[AgentEvent]:
        # Messages with a parent_tool_use_id come from sub-agents; only the
        # main agent's turn is shown and stored.
        match message:
            case sdk.StreamEvent(parent_tool_use_id=None):
                return self._map_stream_event(message.event)
            case sdk.AssistantMessage(parent_tool_use_id=None):
                return self._map_assistant(message)
            case sdk.UserMessage(parent_tool_use_id=None):
                return self._map_tool_results(message)
            case sdk.SystemMessage(subtype="init"):
                return self._map_init(message.data)
            case sdk.RateLimitEvent():
                return self._map_rate_limit(message.rate_limit_info)
            case sdk.ResultMessage():
                self.finished = True
                return self._map_result(message)
        log.debug("Ignoring Claude message %s", type(message).__name__)
        return []

    def _map_stream_event(self, event: dict[str, Any]) -> list[AgentEvent]:
        delta = event.get("delta")
        if event.get("type") != "content_block_delta" or not isinstance(delta, dict):
            return []
        if delta.get("type") != "text_delta" or not isinstance(delta.get("text"), str):
            return []
        return [TextDelta(text=delta["text"])]

    def _map_assistant(self, message: sdk.AssistantMessage) -> list[AgentEvent]:
        if message.error is not None:
            text = "".join(b.text for b in message.content if isinstance(b, sdk.TextBlock))
            kind = ASSISTANT_ERROR_KINDS.get(message.error, "other")
            return [Error(kind=kind, message=text.strip() or message.error)]

        events: list[AgentEvent] = []
        for block in message.content:
            match block:
                case sdk.TextBlock(text=text) if text.strip():
                    events.append(AssistantMessage(text=text))
                case sdk.ToolUseBlock() | sdk.ServerToolUseBlock():
                    events.append(
                        ToolCall(
                            call_id=block.id,
                            name=block.name,
                            summary=summarize_tool(block.name, block.input),
                            input=block.input,
                            edited_paths=edited_paths(block.name, block.input),
                            read_paths=read_paths(block.name, block.input),
                        )
                    )
                case sdk.ServerToolResultBlock():
                    events.append(ToolResult(call_id=block.tool_use_id, ok=True))
        return events

    def _map_tool_results(self, message: sdk.UserMessage) -> list[AgentEvent]:
        if isinstance(message.content, str):
            return []
        return [
            ToolResult(
                call_id=block.tool_use_id,
                ok=not block.is_error,
                output_preview=tool_output_text(block.content),
            )
            for block in message.content
            if isinstance(block, sdk.ToolResultBlock)
        ]

    def _map_init(self, data: dict[str, Any]) -> list[AgentEvent]:
        session_id = data.get("session_id")
        if not isinstance(session_id, str):
            return []
        model = data.get("model")
        return [
            SessionStarted(
                provider="claude",
                native_id=session_id,
                model=model if isinstance(model, str) else None,
            )
        ]

    def _map_rate_limit(self, info: sdk.RateLimitInfo) -> list[AgentEvent]:
        # Claude Code reports every window's utilization in `unifiedWindows`, which
        # the SDK only keeps in `raw` (see the recorded fixtures).
        self._limits_used = limits_used(info.raw.get("unifiedWindows")) or self._limits_used
        if info.status != "rejected":
            return []
        message = "Claude usage limit reached"
        if info.resets_at:
            message += f" (resets at {datetime.fromtimestamp(info.resets_at):%H:%M})"
        return [Error(kind="rate_limit", message=message + ".")]

    def _map_result(self, message: sdk.ResultMessage) -> list[AgentEvent]:
        done = Done(
            usage=message.usage,
            tokens=token_count(message.usage),
            cost_usd=message.total_cost_usd,
            limits_used=self._limits_used,
        )
        # An interrupted turn ends with an error result; that is not a failure.
        interrupted = (message.terminal_reason or "").startswith("aborted")
        if not message.is_error or interrupted or self._error_kinds:
            return [done]
        detail = message.result or "; ".join(message.errors or []) or message.subtype
        return [Error(kind=error_kind_for_status(message.api_error_status), message=detail), done]


async def with_context_usage(client: sdk.ClaudeSDKClient, done: Done) -> Done:
    """The turn's Done with how full the context is; best effort, for the meter."""
    try:
        usage = await asyncio.wait_for(client.get_context_usage(), CONTEXT_USAGE_TIMEOUT_S)
    # The SDK raises plain Exception for failed or timed-out control requests.
    except Exception as exc:  # noqa: BLE001
        log.warning("Couldn't read Claude's context usage: %s", exc)
        return done
    tokens, window = usage.get("totalTokens"), usage.get("maxTokens")
    if not isinstance(tokens, int) or not isinstance(window, int):
        return done
    # maxTokens is the effective limit, i.e. where Claude Code would auto-compact.
    return done.model_copy(update={"context_tokens": tokens, "context_window": window})


class ClaudeSession:
    provider: Provider = "claude"

    def __init__(self, *, cwd: Path, model: str | None, native_id: str | None) -> None:
        self.native_id = native_id
        self._cwd = cwd
        self._model = model
        self._client: sdk.ClaudeSDKClient | None = None

    async def send(self, text: str) -> AsyncIterator[AgentEvent]:
        turn = TurnMapper()
        try:
            client = await self._connected_client()
            await client.query(text)
            async for message in client.receive_response():
                for event in turn.map(message):
                    if self._is_known_session(event):
                        continue
                    if isinstance(event, Done):
                        event = await with_context_usage(client, event)
                    yield event
        except sdk.ClaudeSDKError as exc:
            await self._disconnect()
            yield Error(kind="process", message=f"Claude Code stopped: {exc}")
            return

        if not turn.finished:
            await self._disconnect()
        for event in turn.finish():
            yield event

    async def interrupt(self) -> None:
        if self._client is None:
            return
        try:
            await self._client.interrupt()
        except sdk.ClaudeSDKError as exc:
            # The running send() reports the dead process itself.
            log.warning("Claude interrupt failed: %s", exc)

    async def set_model(self, model: str) -> None:
        self._model = model
        if self._client is None:
            return
        try:
            await self._client.set_model(model)
        except sdk.ClaudeSDKError as exc:
            # The next send() reconnects with self._model.
            log.warning("Claude set_model failed, reconnecting on next prompt: %s", exc)
            await self._disconnect()

    async def close(self) -> None:
        await self._disconnect()

    async def _connected_client(self) -> sdk.ClaudeSDKClient:
        if self._client is not None:
            return self._client
        # Reconnecting after a crash resumes the same Claude session.
        options = build_options(cwd=self._cwd, model=self._model, resume_id=self.native_id)
        client = sdk.ClaudeSDKClient(options)
        await client.connect()
        self._client = client
        return client

    async def _disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.disconnect()

    def _is_known_session(self, event: AgentEvent) -> bool:
        # Claude Code sends its init message every turn; report a session once.
        if not isinstance(event, SessionStarted):
            return False
        if event.native_id == self.native_id:
            return True
        self.native_id = event.native_id
        return False


class ClaudeAdapter:
    provider: Provider = "claude"

    async def open(self, *, cwd: Path, model: str | None, resume_id: str | None) -> ClaudeSession:
        # No process starts here; the first send() connects.
        return ClaudeSession(cwd=cwd, model=model, native_id=resume_id)

    async def list_models(self) -> list[ModelInfo]:
        # Claude Code lists its models in the initialize response; the SDK has
        # no call for it, so this starts a short-lived process.
        options = build_options(cwd=None, model=None, resume_id=None)
        try:
            async with sdk.ClaudeSDKClient(options) as client:
                info = await client.get_server_info() or {}
        except sdk.ClaudeSDKError as exc:
            raise ProviderUnavailable(f"Claude Code didn't start: {exc}") from exc
        return parse_models(info.get("models"))

    async def close(self) -> None:
        # Each ClaudeSession owns its process and closes it itself.
        pass
