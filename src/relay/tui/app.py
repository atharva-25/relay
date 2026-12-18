"""Relay's Textual app: one chat screen over the core runtime."""

import asyncio
import logging
import time
from collections.abc import Iterable, Mapping
from importlib.metadata import version
from pathlib import Path

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.content import Content
from textual.widgets import Input, Static
from textual.worker import Worker, WorkerState

from relay.config import Config
from relay.core.adapters.base import Adapter
from relay.core.commands import (
    AskWaitOrInterrupt,
    Changed,
    CommandContext,
    CommandResult,
    Message,
    Opened,
    PickConversation,
    PickModel,
    Pinned,
    Remembered,
    is_command,
    open_conversation,
    run_command,
    select_model,
)
from relay.core.conversations import Conversation
from relay.core.events import Error, Provider
from relay.core.models import ModelRegistry
from relay.core.store import Store
from relay.tui.screens.model_picker import ModelPickerScreen
from relay.tui.screens.resume import ResumeScreen
from relay.tui.screens.wait_or_interrupt import WaitOrInterruptScreen
from relay.tui.theme import RELAY_THEME
from relay.tui.widgets.chat import PROVIDER_NAMES, ChatView
from relay.tui.widgets.prompt import CommandHints, PromptInput
from relay.tui.widgets.status import State, StatusBar

log = logging.getLogger(__name__)

QUIT_CONFIRM_S = 2.0
SLOW_COMMAND_S = 0.5

KEY_HINTS = (("esc", "interrupt"), ("↑", "history"), ("ctrl+c", "quit"))

CSS = """
#header { height: 1; padding: 0 2; background: $surface; }
#brand { width: 1fr; }
#version { width: auto; color: $text-disabled; }

#chat { height: 1fr; padding: 0 1 1 1; align-horizontal: center; scrollbar-size-vertical: 1; }
#welcome {
    width: 64; height: auto; margin: 1 0 2 0; padding: 1 3;
    border: round $panel-lighten-2;
}
.row { height: auto; margin-top: 1; padding: 0 1; border-left: blank; }
.row.user { background: $panel; border-left: tall $accent; }
.row .label { width: 8; }
.row > Markdown { width: 1fr; height: auto; margin: 0; padding: 0; }
.row > Static { width: 1fr; }
.tool { padding-left: 10; }
.notice { margin-top: 1; color: $text-muted; text-align: center; }
.notice.pin { color: $accent; }
.error-block {
    height: auto; margin: 1 0 0 10; padding: 0 1;
    border-left: tall $error; background: $error 10%;
}
.error { color: $error; text-style: bold; }
.error-detail { color: $text-muted; }
.info {
    margin: 1 0 0 10; padding: 0 1;
    border-left: tall $panel-lighten-2; color: $text-muted;
}

#composer {
    height: auto; margin: 0 1; padding: 0 1;
    border: round $panel-lighten-2;
}
#composer:focus-within { border: round $accent; }
#prompt-mark { width: 2; color: $accent; text-style: bold; }
#prompt, #prompt:focus {
    height: 1; padding: 0; border: none; background: $background; background-tint: $foreground 0%;
}
#hints { height: auto; max-height: 6; margin: 0 2; padding: 0 1; }

#footer { height: 1; padding: 0 2; background: $surface; }
#status { width: 1fr; text-wrap: nowrap; text-overflow: ellipsis; }
#keys { width: auto; padding-left: 3; }
Screen.-narrow #keys { display: none; }

ModalScreen { align: center middle; background: $background 60%; }
.dialog {
    width: 76; max-width: 90%; height: auto; max-height: 80%; padding: 1 2;
    border: round $accent; border-title-color: $accent; border-title-style: bold;
    background: $surface;
}
.dialog Input, .dialog Input:focus {
    height: 1; margin-bottom: 1; padding: 0 1; border: none;
    background: $panel; background-tint: $foreground 0%;
}
.dialog OptionList, .dialog OptionList:focus {
    height: auto; max-height: 20; padding: 0; border: none;
    background: $surface; background-tint: $foreground 0%;
}
.dialog-keys { margin-top: 1; color: $text-disabled; }
"""


def display_path(path: Path) -> str:
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


def brand(path: Path) -> Content:
    return Content.assemble(("◆ Relay", "bold $accent"), "   ", (display_path(path), "$text-muted"))


def key_hints() -> Content:
    hints = [
        Content.assemble((key, "bold"), (f" {action}", "$text-muted")) for key, action in KEY_HINTS
    ]
    return Content("   ").join(hints)


async def wait_for(workers: Iterable[Worker[None]]) -> None:
    """Wait until the workers end. Their failures were already shown when they happened."""
    await asyncio.gather(*(worker.wait() for worker in workers), return_exceptions=True)


class RelayApp(App[None]):
    TITLE = "Relay"
    CSS = CSS
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-wide")]
    BINDINGS = [
        Binding("escape", "interrupt", "Interrupt", show=False),
        Binding("ctrl+c", "quit_request", "Quit", show=False, priority=True),
    ]

    ctx: CommandContext

    def __init__(
        self,
        *,
        cwd: Path,
        config: Config,
        adapters: Mapping[Provider, Adapter],
        db_path: Path | str,
        provider: Provider,
    ) -> None:
        super().__init__()
        self.register_theme(RELAY_THEME)
        self.theme = RELAY_THEME.name
        self._cwd = cwd
        self._config = config
        self._adapters = adapters
        self._db_path = db_path
        self._provider = provider
        self._store: Store | None = None
        self._turn: Worker[None] | None = None
        self._state: State = "idle"
        self._quit_requested_at = 0.0

    def compose(self) -> ComposeResult:
        with Horizontal(id="header"):
            yield Static(brand(self._cwd), id="brand")
            yield Static(f"v{version('relay')}", markup=False, id="version")
        yield ChatView()
        with Horizontal(id="composer"):
            yield Static("❯", id="prompt-mark")
            yield PromptInput()
        yield CommandHints()
        with Horizontal(id="footer"):
            yield StatusBar()
            yield Static(key_hints(), id="keys")

    async def on_mount(self) -> None:
        self._store = await Store.open(self._db_path)
        conversation = await Conversation.create(
            store=self._store,
            adapters=self._adapters,
            cwd=self._cwd,
            provider=self._provider,
            model=self._config.default_model(self._provider),
            seed_token_budget=self._config.context.seed_token_budget,
            refresh_at_percent=self._config.context.refresh_at_percent,
        )
        self.ctx = CommandContext(
            store=self._store,
            adapters=self._adapters,
            cwd=self._cwd,
            config=self._config,
            models=ModelRegistry(
                self._adapters,
                {provider: self._config.default_model(provider) for provider in self._adapters},
            ),
            conversation=conversation,
        )
        self._refresh_status()
        self.query_one(PromptInput).focus()

    async def on_unmount(self) -> None:
        """Stop the provider processes before the app's event loop goes away."""
        # Textual cancels workers at exit without waiting for them. A cancelled
        # turn still records what its session saw, so let it finish first.
        workers = list(self.workers)
        for worker in workers:
            worker.cancel()
        await wait_for(workers)
        if self._store is None:
            return
        await self.ctx.conversation.close()
        for adapter in self._adapters.values():
            await adapter.close()
        await self._store.close()

    @on(Input.Changed, "#prompt")
    def _on_prompt_changed(self, event: Input.Changed) -> None:
        self.query_one(CommandHints).show_for(event.value)

    @on(Input.Submitted, "#prompt")
    def _on_prompt_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        if not is_command(text) and self.ctx.conversation.working:
            self.notify("The agent is still working. Wait, or press Esc to interrupt.")
            return
        prompt = self.query_one(PromptInput)
        prompt.remember(text)
        prompt.clear()
        if is_command(text):
            self.run_worker(self._run_command(text), group="commands", exit_on_error=False)
        else:
            self._turn = self.run_worker(self._run_turn(text), group="turn", exit_on_error=False)

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        # A bug in Relay shouldn't close the app and lose the user's place.
        if event.state != WorkerState.ERROR:
            return
        error = event.worker.error
        log.error("Unexpected error in %s", event.worker.name, exc_info=error)
        self.query_one(ChatView).add_error(
            "Relay hit an unexpected error — try again, or restart and /resume",
            f"{type(error).__name__}: {error}",
        )
        self._set_state("error")

    def action_interrupt(self) -> None:
        if self.ctx.conversation.working:
            self.run_worker(self.ctx.conversation.interrupt(), group="interrupt")

    def action_quit_request(self) -> None:
        now = time.monotonic()
        if now - self._quit_requested_at < QUIT_CONFIRM_S:
            self.exit()
            return
        self._quit_requested_at = now
        self.notify("Press Ctrl+C again to quit.", timeout=QUIT_CONFIRM_S)

    async def _run_turn(self, text: str) -> None:
        conversation = self.ctx.conversation
        provider = conversation.record.provider
        chat = self.query_one(ChatView)
        self._set_state("working")
        failed = False
        async for event in conversation.send_prompt(text):
            chat.add_event(event, provider)
            failed = failed or isinstance(event, Error)
            self._refresh_status()  # the first prompt sets the title
        self._set_state("error" if failed else "idle")

    async def _run_command(self, line: str) -> None:
        # Listing models can start a provider process and take a few seconds.
        name = line.split()[0]
        slow = self.set_timer(SLOW_COMMAND_S, lambda: self.notify(f"Working on {name}…"))
        try:
            result = await run_command(line, self.ctx)
        finally:
            slow.stop()
        await self._apply(result)

    async def _apply(self, result: CommandResult) -> None:
        chat = self.query_one(ChatView)
        match result:
            case Message(text=text):
                chat.add_info(text)
            case Changed(notice=notice):
                chat.add_event(notice, None)
            case Pinned(event=event):
                chat.add_event(event, None)
            case Remembered(events=events):
                for event in events:
                    chat.add_event(event, None)
            case Opened(conversation=conversation):
                self._set_state("idle")
                await chat.show_history(await conversation.history())
            case PickConversation():
                await self._pick_conversation(result)
            case PickModel():
                await self._pick_model(result)
            case AskWaitOrInterrupt(question=question, retry=retry):
                choice = await self.push_screen(
                    WaitOrInterruptScreen(question), wait_for_dismiss=True
                )
                if choice is None:
                    return
                if choice == "interrupt":
                    await self.ctx.conversation.interrupt()
                if self._turn is not None:
                    await wait_for([self._turn])
                await self._apply(await retry())
        self._refresh_status()

    async def _pick_conversation(self, result: PickConversation) -> None:
        if not result.conversations:
            self.query_one(ChatView).add_info("No previous conversations in this project.")
            return
        chosen = await self.push_screen(ResumeScreen(result.conversations), wait_for_dismiss=True)
        if chosen is not None:
            await self._apply(await open_conversation(self.ctx, chosen))

    async def _pick_model(self, result: PickModel) -> None:
        chat = self.query_one(ChatView)
        for provider, reason in result.unavailable.items():
            chat.add_error(
                f"Couldn't list {PROVIDER_NAMES[provider]} models — showing the configured "
                "default only",
                reason,
            )
        if not any(result.models.values()):
            return
        record = self.ctx.conversation.record
        chosen = await self.push_screen(
            ModelPickerScreen(result.models, (record.provider, record.model)),
            wait_for_dismiss=True,
        )
        if chosen is not None:
            await self._apply(await select_model(self.ctx, *chosen))

    def _set_state(self, state: State) -> None:
        self._state = state
        self._refresh_status()

    def _refresh_status(self) -> None:
        conversation = self.ctx.conversation
        self.query_one(StatusBar).show(conversation.record, self._state, conversation.context_fill)
