"""A modal list with a filter box: type to filter, ↑/↓ to move, Enter to pick, Esc to cancel."""

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

DIALOG_KEYS = "↑↓ move   enter select   esc cancel"


class PickerScreen[T](ModalScreen[T | None]):
    BINDINGS = [
        Binding("escape", "dismiss(None)", show=False),
        Binding("up", "move(-1)", show=False),
        Binding("down", "move(1)", show=False),
    ]

    def __init__(self, title: str) -> None:
        super().__init__()
        self._title = title

    def options(self, query: str) -> list[Option]:
        """The options to show for what's typed in the filter box."""
        raise NotImplementedError

    def result(self, option_id: str) -> T:
        raise NotImplementedError

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog") as dialog:
            dialog.border_title = self._title
            yield Input(placeholder="Type to filter…")
            yield OptionList()
            yield Static(DIALOG_KEYS, markup=False, classes="dialog-keys")

    def on_mount(self) -> None:
        self._fill("")

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._fill(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.query_one(OptionList).action_select()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option_id is not None:
            self.dismiss(self.result(event.option_id))

    def action_move(self, step: int) -> None:
        option_list = self.query_one(OptionList)
        if step < 0:
            option_list.action_cursor_up()
        else:
            option_list.action_cursor_down()

    def _fill(self, query: str) -> None:
        option_list = self.query_one(OptionList)
        option_list.set_options(self.options(query))
        enabled = [i for i, option in enumerate(option_list.options) if not option.disabled]
        option_list.highlighted = enabled[0] if enabled else None
