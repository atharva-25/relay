"""Context Guard: keep each agent's context from silently rotting.

Two checks: how full a session's context window is (refresh it from the brief
before the provider's own lossy auto-compaction), and whether the agent is stuck
re-running the same failing call.
"""

from relay.core.events import AgentEvent, Done, Provider, ToolCall, ToolResult

DEFAULT_REFRESH_PERCENT = 75
STUCK_REPEATS = 3


def context_percent(done: Done) -> int | None:
    if done.context_tokens is None or not done.context_window:
        return None
    return round(100 * done.context_tokens / done.context_window)


def other_provider(provider: Provider) -> Provider:
    return "codex" if provider == "claude" else "claude"


def refresh_notice(provider: Provider, percent: int | None) -> str:
    reason = f"was {percent}% full" if percent is not None else "was compacted on request"
    return (
        f"{provider}'s context {reason}: started a fresh {provider} session from the brief "
        "and recent turns, before its own auto-compaction could lose details"
    )


def stuck_notice(provider: Provider, summary: str) -> str:
    return (
        f"{provider} ran “{summary}” {STUCK_REPEATS} times and it failed each time: "
        f"stopped the turn. Try /switch {other_provider(provider)} for a fresh look."
    )


class LoopWatch:
    """Spots a turn re-running the same failing call."""

    def __init__(self) -> None:
        self._summaries: dict[str, str] = {}
        self._failures: dict[str, int] = {}

    def stuck_on(self, event: AgentEvent) -> str | None:
        """The call's summary once it has failed STUCK_REPEATS times in this turn."""
        match event:
            case ToolCall(call_id=call_id, summary=summary):
                self._summaries[call_id] = summary
            case ToolResult(call_id=call_id, ok=False) if call_id in self._summaries:
                summary = self._summaries[call_id]
                self._failures[summary] = self._failures.get(summary, 0) + 1
                if self._failures[summary] == STUCK_REPEATS:
                    return summary
        return None
