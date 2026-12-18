import time
from collections.abc import Mapping
from typing import Literal

from textual.content import Content
from textual.widgets import Static

from relay.core.events import Provider
from relay.core.store import ConversationRecord
from relay.tui.theme import PROVIDER_COLORS

State = Literal["idle", "working", "error"]

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_INTERVAL_S = 0.1
SEPARATOR = Content.styled("  │  ", "$text-disabled")


def elapsed(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


def fill_style(percent: int) -> str:
    if percent >= 90:
        return "$error"
    if percent >= 70:
        return "$warning"
    return "$text-muted"


class StatusBar(Static):
    """provider · model · state · context fill · "title"."""

    def __init__(self) -> None:
        super().__init__("", id="status")
        self._shown: tuple[ConversationRecord, State, Mapping[Provider, int]] | None = None
        self._working_since = 0.0

    def on_mount(self) -> None:
        self.set_interval(SPINNER_INTERVAL_S, self._animate)

    def show(
        self, record: ConversationRecord, state: State, context_fill: Mapping[Provider, int]
    ) -> None:
        was_working = self._shown is not None and self._shown[1] == "working"
        if state == "working" and not was_working:
            self._working_since = time.monotonic()
        self._shown = (record, state, context_fill)
        self._render_status()

    def _animate(self) -> None:
        if self._shown is not None and self._shown[1] == "working":
            self._render_status()

    def _render_status(self) -> None:
        assert self._shown is not None
        record, state, context_fill = self._shown
        color = PROVIDER_COLORS[record.provider]
        parts: list[Content] = [
            Content.assemble(
                ("● ", color),
                (record.provider, f"bold {color}"),
                f" · {record.model or 'default model'}",
            ),
            self._state(state),
        ]
        if context_fill:
            # The current provider first; the other one's fill matters when switching back.
            order = sorted(context_fill, key=lambda provider: provider != record.provider)
            fills = [
                Content.assemble(
                    (f"{p} ", "$text-muted"), (f"{context_fill[p]}%", fill_style(context_fill[p]))
                )
                for p in order
            ]
            muted_dot = Content.styled(" · ", "$text-muted")
            parts.append(Content.assemble(("ctx ", "$text-muted"), muted_dot.join(fills)))
        if record.title:
            parts.append(Content.styled(f"“{record.title}”", "italic $text-muted"))
        self.update(SEPARATOR.join(parts))

    def _state(self, state: State) -> Content:
        match state:
            case "working":
                spent = time.monotonic() - self._working_since
                frame = SPINNER[int(spent / SPINNER_INTERVAL_S) % len(SPINNER)]
                return Content.assemble(
                    (f"{frame} working", "$accent"), (f" {elapsed(spent)}", "$text-muted")
                )
            case "error":
                return Content.styled("✗ error", "$error")
        return Content.styled("✓ idle", "$success")
