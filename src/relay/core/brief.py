"""The Living Brief: what any agent joining a conversation must know.

Built from Relay's event log alone, so it costs no model call and stays small
however long the conversation gets.
"""

from dataclasses import dataclass, field
from pathlib import Path
from textwrap import indent

from relay.core.events import Pin, Provider, ToolCall, ToolResult, Unpin, UserMessage
from relay.core.store import StoredEvent

HEADING = "## Brief"
GOAL_MAX_CHARS = 500
FAILURE_DETAIL_CHARS = 120
MAX_FAILURES = 5
MAX_FILES = 20


@dataclass
class Brief:
    goal: str | None = None
    prompt_count: int = 0
    pins: list[str] = field(default_factory=list)
    # Failed calls not fixed since: summary → error line, oldest first.
    failures: dict[str, str] = field(default_factory=dict)
    # Changed file → the providers that changed it, in order.
    files: dict[str, list[Provider]] = field(default_factory=dict)


def build_brief(events: list[StoredEvent], root: Path) -> Brief:
    brief = Brief()
    calls: dict[str, ToolCall] = {}
    for stored in events:
        match stored.event:
            case UserMessage(text=text):
                brief.prompt_count += 1
                if brief.goal is None:
                    brief.goal = _clip(text.strip(), GOAL_MAX_CHARS)
            case Pin(text=text):
                brief.pins.append(text)
            case Unpin(text=text) if text in brief.pins:
                brief.pins.remove(text)
            case ToolCall() as call:
                calls[call.call_id] = call
            case ToolResult(call_id=call_id, ok=ok, output_preview=preview) if call_id in calls:
                _note_result(brief, calls.pop(call_id), ok, preview, stored.provider, root)
    return brief


def _note_result(
    brief: Brief,
    call: ToolCall,
    ok: bool,
    preview: str,
    provider: Provider | None,
    root: Path,
) -> None:
    # A later run of the same call replaces the earlier outcome: fixed failures drop out.
    brief.failures.pop(call.summary, None)
    if not ok:
        brief.failures[call.summary] = _error_line(preview)
        return
    if provider is None:
        return
    for path in call.edited_paths:
        changed_by = brief.files.setdefault(_relative(path, root), [])
        if provider not in changed_by:
            changed_by.append(provider)


def _error_line(preview: str) -> str:
    # The last line is usually the actual error (an exception, a test summary);
    # the first is often just the command echo.
    lines = [line.strip() for line in preview.splitlines() if line.strip()]
    return _clip(lines[-1], FAILURE_DETAIL_CHARS) if lines else "failed"


def _relative(path: str, root: Path) -> str:
    candidate = Path(path)
    return str(candidate.relative_to(root)) if candidate.is_relative_to(root) else path


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render_brief(brief: Brief, *, with_goal: bool) -> str:
    """The brief as a `## Brief` section, or "" when there is nothing to tell."""
    sections = []
    if with_goal and brief.goal:
        sections.append(f"Original request:\n{indent(brief.goal, '  ')}")
    if brief.pins:
        pins = [f"{number}. {pin}" for number, pin in enumerate(brief.pins, 1)]
        sections.append("\n".join(["Pinned by the user (always follow these):", *pins]))
    if brief.failures:
        recent = list(brief.failures.items())[-MAX_FAILURES:]
        failures = [f"- {summary} → {error}" for summary, error in recent]
        sections.append("\n".join(["Still failing (don't retry these unchanged):", *failures]))
    if brief.files:
        files = [f"- {path} ({', '.join(who)})" for path, who in brief.files.items()]
        if len(files) > MAX_FILES:
            files = [*files[:MAX_FILES], f"… and {len(files) - MAX_FILES} more"]
        sections.append("\n".join(["Files changed in this conversation:", *files]))
    if not sections:
        return ""
    return "\n\n".join([HEADING, *sections])
