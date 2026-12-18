"""The prompt input: history on ↑/↓ and slash-command completion."""

from textual.binding import Binding
from textual.content import Content
from textual.suggester import SuggestFromList
from textual.widgets import Input, Static

from relay.core.commands import ALIASES, COMMANDS

COMMAND_NAMES = [*COMMANDS, *ALIASES]


def matching_commands(text: str) -> list[str]:
    """Commands that complete what's typed, while only a command name has been typed."""
    if not text.startswith("/") or " " in text:
        return []
    return [name for name in COMMAND_NAMES if name.startswith(text.lower())]


class PromptInput(Input):
    BINDINGS = [
        Binding("up", "history(-1)", show=False),
        Binding("down", "history(1)", show=False),
        Binding("tab", "complete", show=False),
    ]

    def __init__(self) -> None:
        super().__init__(
            placeholder="Ask anything · /help for commands",
            suggester=SuggestFromList(COMMAND_NAMES, case_sensitive=False),
            id="prompt",
        )
        self._history: list[str] = []
        self._history_index = 0

    def remember(self, text: str) -> None:
        if not self._history or self._history[-1] != text:
            self._history.append(text)
        self._history_index = len(self._history)

    def action_history(self, step: int) -> None:
        if not self._history:
            return
        self._history_index = max(0, min(len(self._history), self._history_index + step))
        at_end = self._history_index == len(self._history)
        self.value = "" if at_end else self._history[self._history_index]
        self.cursor_position = len(self.value)

    def action_complete(self) -> None:
        matches = matching_commands(self.value)
        if matches:
            self.value = matches[0] + " "
            self.cursor_position = len(self.value)


class CommandHints(Static):
    """The commands matching what's typed, shown under the input."""

    def __init__(self) -> None:
        super().__init__("", id="hints")
        self.display = False

    def show_for(self, text: str) -> None:
        names = matching_commands(text)
        self.display = bool(names)
        if not names:
            return
        width = max(len(name) for name in names)
        # The first match is what Tab completes to.
        lines = [
            Content.assemble(
                (f"{name:<{width}}  ", "bold $accent" if i == 0 else "bold"),
                (COMMANDS[ALIASES.get(name, name)], "$text-muted"),
            )
            for i, name in enumerate(names)
        ]
        self.update(Content("\n").join(lines))
