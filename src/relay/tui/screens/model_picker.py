from textual.content import Content
from textual.widgets.option_list import Option

from relay.core.adapters.base import ModelInfo
from relay.core.commands import matches
from relay.core.events import Provider
from relay.tui.screens.picker import PickerScreen
from relay.tui.theme import PROVIDER_COLORS


class ModelPickerScreen(PickerScreen[tuple[Provider, str]]):
    """Pick a model from either provider; returns (provider, model id)."""

    def __init__(
        self, models: dict[Provider, list[ModelInfo]], current: tuple[Provider, str | None]
    ) -> None:
        super().__init__("Change model")
        self._models = models
        self._current = current
        self._choices: list[tuple[Provider, str]] = []

    def options(self, query: str) -> list[Option]:
        self._choices = []
        options = []
        for provider, models in self._models.items():
            found = [m for m in models if matches(f"{provider} {m.id} {m.name}", query)]
            if not found:
                continue
            header = Content.styled(provider, f"bold {PROVIDER_COLORS[provider]}")
            options.append(Option(header, disabled=True))
            for model in found:
                marker = "●" if (provider, model.id) == self._current else " "
                label = Content.assemble(
                    (f" {marker} ", "$accent"),
                    model.name,
                    (f"  {model.description}", "$text-muted"),
                )
                options.append(Option(label.rstrip(), id=str(len(self._choices))))
                self._choices.append((provider, model.id))
        return options

    def result(self, option_id: str) -> tuple[Provider, str]:
        return self._choices[int(option_id)]
