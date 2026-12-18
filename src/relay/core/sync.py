"""Seed and catch-up rendering.

A provider session gets the events it hasn't seen, rendered as a compact
<relay-context> block that is prepended to the new prompt.
"""

from dataclasses import dataclass, field

from relay.core.brief import Brief, render_brief
from relay.core.events import (
    AssistantMessage,
    Error,
    Pin,
    ToolCall,
    ToolResult,
    Unpin,
    UserMessage,
)
from relay.core.seen import SeenFiles, render_seen_files
from relay.core.store import StoredEvent

CHARS_PER_TOKEN = 4
DEFAULT_SEED_TOKEN_BUDGET = 10_000
# Older turns are one line each: the brief carries what they established.
RECENT_FULL_TURNS = 3
COLLAPSED_PART_CHARS = 80
GIT_SECTION_MAX_CHARS = 2_000

INTRO = (
    "You are continuing a conversation that another coding agent worked on in this\n"
    "same project folder. The files on disk already contain its changes."
)
BRIEF_ONLY_INTRO = "The user updated this conversation's brief. Follow it from now on."
SEED_HEADING = "## Conversation so far"
CATCH_UP_HEADING = "## What happened since you last saw this conversation"
GIT_HEADING = "## Uncommitted changes"


@dataclass
class ToolLine:
    call_id: str
    summary: str
    ok: bool | None = None


@dataclass
class Turn:
    """One user prompt and what the agent did with it."""

    prompt: str | None = None
    agent: str | None = None
    answer: str | None = None
    tools: list[ToolLine] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return self.prompt is None and self.answer is None and not self.tools and not self.errors


def group_turns(events: list[StoredEvent]) -> list[Turn]:
    """Group events into turns; text deltas, notices and bookkeeping events are dropped."""
    turns: list[Turn] = []
    for stored in events:
        event = stored.event
        if isinstance(event, UserMessage):
            turns.append(Turn(prompt=event.text))
            continue
        if not turns:
            turns.append(Turn())
        turn = turns[-1]
        if stored.provider is not None:
            turn.agent = stored.provider
        match event:
            case AssistantMessage(text=text):
                turn.answer = text  # the last message is the agent's final word
            case ToolCall(call_id=call_id, summary=summary):
                turn.tools.append(ToolLine(call_id, summary))
            case ToolResult(call_id=call_id, ok=ok):
                for tool in turn.tools:
                    if tool.call_id == call_id:
                        tool.ok = ok
            case Error(message=message):
                turn.errors.append(message)
    return [turn for turn in turns if not turn.is_empty()]


def _labelled(label: str, text: str) -> str:
    lines = text.strip().splitlines() or [""]
    return "\n".join([f"{label}: {lines[0]}", *(f"  {line}" for line in lines[1:])])


def render_turn(turn: Turn) -> str:
    agent = turn.agent or "agent"
    lines = []
    if turn.prompt is not None:
        lines.append(_labelled("user", turn.prompt))
    if turn.answer is not None:
        lines.append(_labelled(agent, turn.answer))
    lines.extend(f"  · {t.summary}{' → failed' if t.ok is False else ''}" for t in turn.tools)
    lines.extend(f"{agent}: (error: {message})" for message in turn.errors)
    return "\n".join(lines)


def _first_line(text: str) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= COLLAPSED_PART_CHARS else line[: COLLAPSED_PART_CHARS - 1] + "…"


def render_collapsed_turn(turn: Turn) -> str:
    parts = []
    if turn.prompt is not None:
        parts.append(f"user: {_first_line(turn.prompt)}")
    reply = turn.answer or (f"(error: {turn.errors[-1]})" if turn.errors else None)
    if reply is None and turn.tools:
        reply = f"(used {len(turn.tools)} tools)"
    if reply is not None:
        parts.append(f"{turn.agent or 'agent'}: {_first_line(reply)}")
    return " → ".join(parts)


def fit_turns(turns: list[Turn], budget_chars: int) -> list[str]:
    """Newest turns in full, older ones collapsed to a line, the oldest dropped.

    Fills from the newest turn backwards. At most RECENT_FULL_TURNS are in full;
    once a turn doesn't fit in full, it and every older turn are collapsed; once
    a collapsed one doesn't fit, it and every older turn are replaced by an
    "(N earlier turns omitted)" line.
    """
    omitted_line = f"({len(turns)} earlier turns omitted)"
    remaining = budget_chars - len(omitted_line) - 1
    kept: list[str] = []
    collapsing = False
    for index, turn in enumerate(reversed(turns)):
        collapsing = collapsing or index == RECENT_FULL_TURNS
        if not collapsing:
            full = render_turn(turn)
            if len(full) + 1 <= remaining:
                kept.append(full)
                remaining -= len(full) + 1
                continue
            collapsing = True
        short = render_collapsed_turn(turn)
        if len(short) + 1 > remaining:
            omitted = len(turns) - index
            return [f"({omitted} earlier turns omitted)", *reversed(kept)]
        kept.append(short)
        remaining -= len(short) + 1
    return list(reversed(kept))


def _git_section(uncommitted: str) -> str:
    if not uncommitted.strip():
        return ""
    text = uncommitted.rstrip()
    if len(text) > GIT_SECTION_MAX_CHARS:
        cut = text[:GIT_SECTION_MAX_CHARS].rsplit("\n", 1)[0]
        text = f"{cut}\n… (more changes not shown)"
    return f"\n\n{GIT_HEADING}\n{text}"


def estimate_tokens(text: str) -> int:
    return len(text) // CHARS_PER_TOKEN


def full_transcript_tokens(events: list[StoredEvent]) -> int:
    """What handing over every turn in full would cost; the yardstick for the brief."""
    return estimate_tokens("\n".join(render_turn(turn) for turn in group_turns(events)))


def render_context(
    missed: list[StoredEvent],
    *,
    first_time: bool,
    uncommitted: str = "",
    budget_tokens: int = DEFAULT_SEED_TOKEN_BUDGET,
    brief: Brief | None = None,
    seen: SeenFiles | None = None,
) -> str:
    """The <relay-context> block to put before the new prompt, or "" if nothing was missed.

    The new prompt itself is never part of this text, so it is never trimmed.
    A changed pin counts as missed, so the current agent learns about it too.
    """
    turns = group_turns(missed)
    pins_changed = any(isinstance(stored.event, Pin | Unpin) for stored in missed)
    if not turns and not pins_changed:
        return ""
    brief_text = ""
    if brief is not None:
        # The original request is only worth repeating once its turn is collapsed.
        with_goal = first_time and brief.prompt_count > RECENT_FULL_TURNS
        brief_text = render_brief(brief, with_goal=with_goal)
    seen_text = render_seen_files(seen) if seen is not None else ""
    seen_part = f"\n\n{seen_text}" if seen_text else ""
    tail = f"{seen_part}{_git_section(uncommitted)}\n</relay-context>\n\n"
    if not turns:
        if not brief_text:
            return ""
        return f"<relay-context>\n{BRIEF_ONLY_INTRO}\n\n{brief_text}{tail}"
    heading = SEED_HEADING if first_time else CATCH_UP_HEADING
    brief_part = f"{brief_text}\n\n" if brief_text else ""
    head = f"<relay-context>\n{INTRO}\n\n{brief_part}{heading}\n"
    budget_chars = budget_tokens * CHARS_PER_TOKEN - len(head) - len(tail)
    body = "\n".join(fit_turns(turns, budget_chars))
    return head + body + tail
