"""The conversation view: prompts, streamed replies, tool one-liners and notices."""

from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.widget import Widget
from textual.widgets import Markdown, Static

from relay.core.commands import COMMANDS
from relay.core.events import (
    AgentEvent,
    AssistantMessage,
    Done,
    Error,
    Notice,
    Pin,
    Provider,
    TextDelta,
    ToolCall,
    ToolResult,
    Unpin,
    UserMessage,
)
from relay.core.store import StoredEvent
from relay.tui.theme import PROVIDER_COLORS

FLUSH_INTERVAL_S = 0.05
RESULT_PREVIEW_CHARS = 80
PROVIDER_NAMES: dict[Provider, str] = {"claude": "Claude", "codex": "Codex"}
LOGIN_COMMANDS: dict[Provider, str] = {"claude": "claude auth login", "codex": "codex login"}
LOGO = ("█▀█ █▀▀ █   ▄▀█ █▄█", "█▀▄ ██▄ █▄▄ █▀█  █ ")
WELCOME_COMMANDS = ("/switch", "/model", "/resume", "/help")


def error_headline(error: Error, provider: Provider | None) -> str:
    """What went wrong and what to do next."""
    if provider is None:
        return "The agent reported an error"
    name = PROVIDER_NAMES[provider]
    other = "codex" if provider == "claude" else "claude"
    match error.kind:
        case "rate_limit":
            return f"{name} hit its usage limit — /switch {other} to continue"
        case "auth":
            return (
                f"{name} isn't logged in — run `{LOGIN_COMMANDS[provider]}` in a terminal, "
                "then send your prompt again"
            )
        case "process":
            return f"{name} stopped — send your prompt again to reconnect, or /switch {other}"
    return f"{name} reported an error"


def plain(text: str, classes: str = "") -> Static:
    """A Static that shows text as-is (agent output may contain [markup])."""
    return Static(text, markup=False, classes=classes)


def tool_line(summary: str, mark: str, mark_style: str, detail: str = "") -> Content:
    return Content.assemble(
        (f"{mark} ", mark_style),
        (summary, "$text-muted"),
        (f"  {detail}" if detail else "", "$error"),
    )


class Row(Horizontal):
    """One labelled entry: `you`, `claude` or `codex`, then the text."""

    def __init__(self, label: str, body: Widget, classes: str) -> None:
        color = PROVIDER_COLORS.get(label, "$accent")
        label_widget = Static(Content.styled(label, f"bold {color}"), classes="label")
        super().__init__(label_widget, body, classes=f"row {classes}")
        self.body = body


class Welcome(Widget):
    """Shown while the chat is empty. Not a Static, so it never counts as chat content."""

    def __init__(self) -> None:
        super().__init__(id="welcome")

    def render(self) -> Content:
        width = max(len(name) for name in WELCOME_COMMANDS)
        commands = [
            Content.assemble(
                (f"{name:<{width}}  ", "bold"), (COMMANDS[name].split(";")[0], "$text-muted")
            )
            for name in WELCOME_COMMANDS
        ]
        return Content("\n").join(
            [
                *(Content.styled(line, "bold $accent") for line in LOGO),
                Content(""),
                Content.styled("One chat for Claude Code and Codex.", "bold"),
                Content.styled("Switch agents mid-task — the context comes along.", "$text-muted"),
                Content(""),
                *commands,
            ]
        )


class ChatView(VerticalScroll):
    def __init__(self) -> None:
        welcome = Welcome()
        super().__init__(welcome, id="chat")
        self._welcome = welcome
        self._streaming: Row | None = None
        self._streamed_text = ""
        self._dirty = False
        self._tools: dict[str, tuple[Static, str]] = {}

    def on_mount(self) -> None:
        self.anchor()
        # Deltas can arrive hundreds of times a second; repaint at most every 50 ms.
        self.set_interval(FLUSH_INTERVAL_S, self._flush)

    def add_event(self, event: AgentEvent, provider: Provider | None) -> None:
        agent = provider or "agent"
        match event:
            case UserMessage(text=text):
                self._add(Row("you", plain(text), "user"))
            case TextDelta(text=text):
                self._stream(agent, text)
            case AssistantMessage(text=text):
                self._end_stream(remove=True)
                self._add(Row(agent, Markdown(text), "assistant"))
            case ToolCall(call_id=call_id, summary=summary):
                line = Static(tool_line(summary, "○", "$text-muted"), classes="tool")
                self._tools[call_id] = (line, summary)
                self._add(line)
            case ToolResult(call_id=call_id, ok=ok, output_preview=preview):
                self._show_result(call_id, ok, preview)
            case Notice(text=text):
                self._add(plain(f"── {text} ──", "notice"))
            case Pin(text=text):
                self._add(plain(f"── pinned: {text} ──", "notice pin"))
            case Unpin(text=text):
                self._add(plain(f"── unpinned: {text} ──", "notice pin"))
            case Error():
                self._end_stream(remove=False)
                self.add_error(error_headline(event, provider), event.message)
            case Done():
                self._end_stream(remove=False)

    def add_error(self, headline: str, detail: str) -> None:
        lines = [plain(f"✗ {headline}", "error")]
        if detail.strip():
            lines.append(plain(detail.strip(), "error-detail"))
        self._add(Vertical(*lines, classes="error-block"))

    def add_info(self, text: str) -> None:
        """Relay's own messages (help, usage hints); not part of the conversation."""
        self._add(plain(text, "info"))

    async def show_history(self, events: list[StoredEvent]) -> None:
        await self.remove_children([child for child in self.children if child is not self._welcome])
        self._welcome.display = not events
        self._end_stream(remove=False)
        self._tools.clear()
        for stored in events:
            self.add_event(stored.event, stored.provider)

    def _stream(self, agent: str, text: str) -> None:
        if self._streaming is None:
            self._streaming = Row(agent, plain(""), "assistant streaming")
            self._streamed_text = ""
            self._add(self._streaming)
        self._streamed_text += text
        self._dirty = True

    def _flush(self) -> None:
        if self._streaming is None or not self._dirty:
            return
        assert isinstance(self._streaming.body, Static)
        self._streaming.body.update(self._streamed_text)
        self._dirty = False

    def _end_stream(self, *, remove: bool) -> None:
        """Stop streaming; the row is replaced by the Markdown reply, or kept if cut short."""
        if self._streaming is None:
            return
        if remove:
            self._streaming.remove()
        else:
            self._flush()
        self._streaming = None

    def _show_result(self, call_id: str, ok: bool, preview: str) -> None:
        if call_id not in self._tools:
            return
        line, summary = self._tools.pop(call_id)
        if ok:
            line.update(tool_line(summary, "✓", "$success"))
            return
        first_line = preview.strip().splitlines()[0] if preview.strip() else "failed"
        line.update(tool_line(summary, "✗", "$error", first_line[:RESULT_PREVIEW_CHARS]))

    def _add(self, widget: Widget) -> None:
        self._welcome.display = False
        self.mount(widget)
