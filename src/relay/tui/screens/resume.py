from datetime import datetime

from textual.content import Content
from textual.widgets.option_list import Option

from relay.core.commands import matches
from relay.core.store import ConversationSummary
from relay.tui.screens.picker import PickerScreen


def describe(conversation: ConversationSummary) -> Content:
    when = datetime.fromisoformat(conversation.last_activity).astimezone()
    details = (
        f"{conversation.provider} · {conversation.message_count} messages · {when:%Y-%m-%d %H:%M}"
    )
    return Content.assemble(
        (conversation.title or "Untitled", "bold"), "\n", (details, "$text-muted")
    )


class ResumeScreen(PickerScreen[str]):
    """Pick one of this project's conversations; returns its id."""

    def __init__(self, conversations: list[ConversationSummary]) -> None:
        super().__init__("Resume a conversation")
        self._conversations = conversations

    def options(self, query: str) -> list[Option]:
        return [
            Option(describe(c), id=c.id)
            for c in self._conversations
            if matches(c.title or "", query)
        ]

    def result(self, option_id: str) -> str:
        return option_id
