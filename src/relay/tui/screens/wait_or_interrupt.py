from typing import Literal

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from relay.tui.screens.picker import DIALOG_KEYS

Choice = Literal["wait", "interrupt"]


class WaitOrInterruptScreen(ModalScreen[Choice | None]):
    """Asked when a command would change session while the agent works."""

    BINDINGS = [Binding("escape", "dismiss(None)", show=False)]

    def __init__(self, question: str) -> None:
        super().__init__()
        self._question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog") as dialog:
            dialog.border_title = self._question
            yield OptionList(
                Option("Wait for the agent to finish", id="wait"),
                Option("Interrupt the agent", id="interrupt"),
            )
            yield Static(DIALOG_KEYS, markup=False, classes="dialog-keys")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss("interrupt" if event.option_id == "interrupt" else "wait")
