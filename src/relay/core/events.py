from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, field_validator

Provider = Literal["claude", "codex"]
ErrorKind = Literal["rate_limit", "auth", "process", "other"]

PREVIEW_LIMIT_BYTES = 2048
INPUT_VALUE_LIMIT_CHARS = 500


def trim_bytes(text: str, limit: int = PREVIEW_LIMIT_BYTES) -> str:
    """Cut text to at most `limit` UTF-8 bytes without splitting a character."""
    encoded = text.encode()
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode(errors="ignore")


class UserMessage(BaseModel):
    type: Literal["user_message"] = "user_message"
    text: str


class SessionStarted(BaseModel):
    type: Literal["session_started"] = "session_started"
    provider: Provider
    native_id: str
    model: str | None = None


class TextDelta(BaseModel):
    type: Literal["text_delta"] = "text_delta"
    text: str


class AssistantMessage(BaseModel):
    type: Literal["assistant_message"] = "assistant_message"
    text: str


class ToolCall(BaseModel):
    type: Literal["tool_call"] = "tool_call"
    call_id: str
    name: str
    summary: str
    input: dict[str, Any] = Field(default_factory=dict)
    # Files this call writes or reads; set by the adapters so the core never matches tool names.
    edited_paths: list[str] = Field(default_factory=list)
    read_paths: list[str] = Field(default_factory=list)

    @field_validator("input")
    @classmethod
    def _trim_input(cls, value: dict[str, Any]) -> dict[str, Any]:
        # File contents in Write/Edit inputs would bloat the event log.
        return {
            key: item[:INPUT_VALUE_LIMIT_CHARS] + "…"
            if isinstance(item, str) and len(item) > INPUT_VALUE_LIMIT_CHARS
            else item
            for key, item in value.items()
        }


class ToolResult(BaseModel):
    type: Literal["tool_result"] = "tool_result"
    call_id: str
    ok: bool
    output_preview: str = ""

    @field_validator("output_preview")
    @classmethod
    def _trim_preview(cls, value: str) -> str:
        return trim_bytes(value)


class Notice(BaseModel):
    type: Literal["notice"] = "notice"
    text: str


class Pin(BaseModel):
    """A rule the user pinned; every agent gets it in the brief."""

    type: Literal["pin"] = "pin"
    text: str


class Unpin(BaseModel):
    type: Literal["unpin"] = "unpin"
    text: str


class Snapshot(BaseModel):
    """The working tree (a git tree id) when a provider session's turn ended."""

    type: Literal["snapshot"] = "snapshot"
    tree: str


class Error(BaseModel):
    type: Literal["error"] = "error"
    kind: ErrorKind
    message: str


class TokenCount(BaseModel):
    """Tokens one turn used, summed over all of its model requests."""

    input: int  # every input token, cached or not
    cached_input: int  # the part of `input` read from the provider's prompt cache
    output: int


class Done(BaseModel):
    type: Literal["done"] = "done"
    usage: dict[str, Any] | None = None
    tokens: TokenCount | None = None
    cost_usd: float | None = None
    # How full the session's context window is at the end of the turn, if the provider says.
    context_tokens: int | None = None
    context_window: int | None = None
    # Percent used of each subscription usage-limit window (e.g. "five_hour"), if reported.
    limits_used: dict[str, float] | None = None


AgentEvent = Annotated[
    UserMessage
    | SessionStarted
    | TextDelta
    | AssistantMessage
    | ToolCall
    | ToolResult
    | Notice
    | Pin
    | Unpin
    | Snapshot
    | Error
    | Done,
    Field(discriminator="type"),
]

_agent_event_adapter: TypeAdapter[AgentEvent] = TypeAdapter(AgentEvent)


def event_to_json(event: AgentEvent) -> str:
    return event.model_dump_json()


def event_from_json(data: str | bytes) -> AgentEvent:
    return _agent_event_adapter.validate_json(data)


def is_stored(event: AgentEvent) -> bool:
    """Text deltas are UI-only; everything else goes into the event log."""
    return not isinstance(event, TextDelta)
