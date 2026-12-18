"""Relay's slash commands. They never reach the agents.

Each command returns a result telling the UI what to show. Commands that change
session while the agent is working return `AskWaitOrInterrupt` instead; once the
turn has ended (waited for, or after `conversation.interrupt()`), the UI calls
its `retry`.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import get_args

from relay.config import Config
from relay.core import memory
from relay.core.adapters.base import Adapter, ModelInfo
from relay.core.brief import render_brief
from relay.core.conversations import Conversation
from relay.core.events import Notice, Pin, Provider, Unpin
from relay.core.models import ModelRegistry
from relay.core.store import ConversationSummary, Store
from relay.core.sync import estimate_tokens, full_transcript_tokens

COMMANDS = {
    "/clear": "start a new conversation (alias /new)",
    "/resume": "open a previous conversation; /resume <text> jumps to the best match",
    "/switch": "switch provider, keep context; /switch claude|codex",
    "/model": "change model; /model <name>, or pick from a list",
    "/pin": "pin a rule every agent must follow; /pin <rule>",
    "/unpin": "remove a pinned rule; /unpin <number>",
    "/remember": "save a project fact every new agent session reads; /remember <fact>",
    "/brief": "show the brief every agent gets on a handoff",
    "/compact": "start this agent afresh from the brief on the next prompt",
    "/help": "list commands and keys",
}
ALIASES = {"/new": "/clear"}
KEYS = {
    "Esc": "interrupt the agent",
    "Ctrl+C twice": "quit",
    "↑": "recall previous input",
}
BUSY_QUESTION = "Agent is still working. Wait or interrupt?"
PROVIDERS: tuple[Provider, ...] = get_args(Provider)


@dataclass
class CommandContext:
    """What commands work on. `conversation` is replaced by /clear and /resume."""

    store: Store
    adapters: Mapping[Provider, Adapter]
    cwd: Path
    config: Config
    models: ModelRegistry
    conversation: Conversation


@dataclass
class Message:
    """Text to show once; not part of the conversation."""

    text: str


@dataclass
class Changed:
    """Provider or model changed; the notice is already in the conversation's log."""

    notice: Notice


@dataclass
class Pinned:
    """A rule was pinned or unpinned; the event is already in the conversation's log."""

    event: Pin | Unpin


@dataclass
class Remembered:
    """Facts were saved to AGENTS.md; the events are already in the conversation's log."""

    events: list[Notice | Pin]


@dataclass
class Opened:
    """Another conversation is now current; show its history."""

    conversation: Conversation


@dataclass
class PickConversation:
    conversations: list[ConversationSummary]


@dataclass
class PickModel:
    models: dict[Provider, list[ModelInfo]]
    # Providers whose models couldn't be listed, and why.
    unavailable: dict[Provider, str] = field(default_factory=dict)


@dataclass
class AskWaitOrInterrupt:
    retry: Callable[[], Awaitable["CommandResult"]]
    question: str = BUSY_QUESTION


CommandResult = (
    Message
    | Changed
    | Pinned
    | Remembered
    | Opened
    | PickConversation
    | PickModel
    | AskWaitOrInterrupt
)


def is_command(text: str) -> bool:
    return text.lstrip().startswith("/")


def help_text() -> str:
    width = max(len(name) for name in [*COMMANDS, *KEYS])
    commands = [f"{name:<{width}}  {description}" for name, description in COMMANDS.items()]
    keys = [f"{key:<{width}}  {description}" for key, description in KEYS.items()]
    return "\n".join(["Commands", *commands, "", "Keys", *keys])


async def run_command(line: str, ctx: CommandContext) -> CommandResult:
    name, _, arg = line.strip().partition(" ")
    name = ALIASES.get(name.lower(), name.lower())
    arg = arg.strip()
    match name:
        case "/clear":
            return await clear(ctx)
        case "/resume":
            return await resume(ctx, arg)
        case "/switch":
            return await switch(ctx, arg)
        case "/model":
            return await model(ctx, arg)
        case "/pin":
            return await pin(ctx, arg)
        case "/unpin":
            return await unpin(ctx, arg)
        case "/remember":
            return await remember(ctx, arg)
        case "/brief":
            return await show_brief(ctx)
        case "/compact":
            return await compact(ctx)
        case "/help":
            return Message(help_text())
    return Message(f"Unknown command {name}. Type /help to see the commands.")


async def clear(ctx: CommandContext) -> CommandResult:
    if ctx.conversation.working:
        return AskWaitOrInterrupt(retry=lambda: clear(ctx))
    current = ctx.conversation.record
    new = await Conversation.create(
        store=ctx.store,
        adapters=ctx.adapters,
        cwd=ctx.cwd,
        provider=current.provider,
        model=current.model,
        seed_token_budget=ctx.config.context.seed_token_budget,
        refresh_at_percent=ctx.config.context.refresh_at_percent,
    )
    return await _make_current(ctx, new)


async def resume(ctx: CommandContext, query: str) -> CommandResult:
    if ctx.conversation.working:
        return AskWaitOrInterrupt(retry=lambda: resume(ctx, query))
    candidates = await resumable_conversations(ctx)
    if not query:
        return PickConversation(candidates)
    match = best_match(candidates, query)
    if match is None:
        return Message(f"No previous conversation matches “{query}”.")
    return await open_conversation(ctx, match.id)


async def resumable_conversations(ctx: CommandContext) -> list[ConversationSummary]:
    """This project's other conversations that have messages, newest first."""
    conversations = await ctx.store.list_conversations(ctx.conversation.record.project_path)
    return [c for c in conversations if c.id != ctx.conversation.id and c.message_count > 0]


def matches(text: str, query: str) -> bool:
    """Whether the text contains every word of the query, ignoring case."""
    text = text.casefold()
    return all(word in text for word in query.casefold().split())


def best_match(conversations: list[ConversationSummary], query: str) -> ConversationSummary | None:
    """The newest conversation whose title contains every word of the query."""
    return next((c for c in conversations if matches(c.title or "", query)), None)


async def open_conversation(ctx: CommandContext, conversation_id: str) -> CommandResult:
    """Make a saved conversation current; used by /resume and the resume picker."""
    if ctx.conversation.working:
        return AskWaitOrInterrupt(retry=lambda: open_conversation(ctx, conversation_id))
    if conversation_id == ctx.conversation.id:
        return Opened(ctx.conversation)
    loaded = await Conversation.load(
        store=ctx.store,
        adapters=ctx.adapters,
        cwd=ctx.cwd,
        conversation_id=conversation_id,
        seed_token_budget=ctx.config.context.seed_token_budget,
        refresh_at_percent=ctx.config.context.refresh_at_percent,
    )
    if loaded is None:
        return Message("That conversation no longer exists.")
    return await _make_current(ctx, loaded)


async def _make_current(ctx: CommandContext, conversation: Conversation) -> Opened:
    await ctx.conversation.close()
    ctx.conversation = conversation
    return Opened(conversation)


async def switch(ctx: CommandContext, arg: str) -> CommandResult:
    current = ctx.conversation.record.provider
    if not arg:
        target = next(provider for provider in PROVIDERS if provider != current)
    elif arg.lower() in PROVIDERS:
        target = PROVIDERS[PROVIDERS.index(arg.lower())]
    else:
        return Message(f"Unknown provider “{arg}”. Use /switch claude or /switch codex.")
    if target == current:
        return Message(f"Already using {target}.")
    target_model = await ctx.conversation.last_model(target) or ctx.models.default(target)
    return await select_model(ctx, target, target_model)


async def model(ctx: CommandContext, name: str) -> CommandResult:
    if not name:
        models = await ctx.models.grouped()
        return PickModel(models, dict(ctx.models.unavailable))
    current = ctx.conversation.record.provider
    found = await ctx.models.find(name, prefer=current)
    if found is None:
        # Not listed (e.g. a full model id): let the current provider judge it.
        return await select_model(ctx, current, name)
    provider, info = found
    return await select_model(ctx, provider, info.id)


async def pin(ctx: CommandContext, rule: str) -> CommandResult:
    if not rule:
        return Message("Usage: /pin <rule>, e.g. /pin use pnpm, never npm")
    # A pin added mid-turn would count as seen by the replying session without
    # ever being sent to it, so it waits for the turn to end.
    if ctx.conversation.working:
        return AskWaitOrInterrupt(retry=lambda: pin(ctx, rule))
    return Pinned(await ctx.conversation.pin(rule))


async def unpin(ctx: CommandContext, arg: str) -> CommandResult:
    if ctx.conversation.working:
        return AskWaitOrInterrupt(retry=lambda: unpin(ctx, arg))
    pins = (await ctx.conversation.brief()).pins
    if not pins:
        return Message("Nothing is pinned.")
    if not arg.isdigit() or not 1 <= int(arg) <= len(pins):
        return Message(f"Usage: /unpin <number>, 1 to {len(pins)}. /brief lists the pins.")
    return Pinned(await ctx.conversation.unpin(pins[int(arg) - 1]))


async def remember(ctx: CommandContext, fact: str) -> CommandResult:
    """Save the fact (or, with none, the pins) to AGENTS.md, and pin the fact."""
    # Waits for the turn for the same reason as /pin.
    if ctx.conversation.working:
        return AskWaitOrInterrupt(retry=lambda: remember(ctx, fact))
    pins = (await ctx.conversation.brief()).pins
    lines = [fact] if fact else pins
    if not lines:
        return Message(
            "Usage: /remember <fact>, e.g. /remember tests need TZ=UTC. "
            "With no text, saves the current pins."
        )
    try:
        saved = memory.remember(Path(ctx.conversation.record.project_path), lines)
    except (OSError, memory.MemorySectionError) as error:
        return Message(f"Couldn't save to AGENTS.md: {error}")
    events: list[Notice | Pin] = [
        await ctx.conversation.add_notice(f"remembered in AGENTS.md: {line}")
        for line in saved.added
    ]
    if saved.claude_md == "created":
        events.append(await ctx.conversation.add_notice("created CLAUDE.md with @AGENTS.md"))
    if saved.claude_md == "updated":
        events.append(await ctx.conversation.add_notice("added @AGENTS.md to CLAUDE.md"))
    # Running sessions read AGENTS.md only when they start; the pin reaches them until then.
    if fact and fact not in pins:
        events.append(await ctx.conversation.pin(fact))
    if not events:
        return Message("Already in AGENTS.md.")
    return Remembered(events)


async def show_brief(ctx: CommandContext) -> CommandResult:
    brief = await ctx.conversation.brief()
    text = render_brief(brief, with_goal=True)
    if not text:
        return Message("The brief is empty: no prompts yet. /pin a rule to add one.")
    full = full_transcript_tokens(await ctx.conversation.history())
    return Message(
        f"{text}\n\n"
        f"Every agent that joins or returns gets this brief plus the latest turns. "
        f"Brief: ~{estimate_tokens(text):,} tokens · whole conversation in full: ~{full:,} tokens."
    )


async def compact(ctx: CommandContext) -> CommandResult:
    provider = ctx.conversation.record.provider
    if not await ctx.conversation.request_compact():
        return Message(f"Nothing to compact: {provider} hasn't started in this conversation yet.")
    return Message(
        f"Your next prompt starts a fresh {provider} session from the brief and recent turns."
    )


async def select_model(ctx: CommandContext, provider: Provider, model: str | None) -> CommandResult:
    """Use this provider and model; used by /switch, /model and the model picker."""
    conversation = ctx.conversation
    record = conversation.record
    if provider == record.provider:
        if model is None or model == record.model:
            return Message(f"Already using {model or 'the default model'}.")
        await conversation.select(provider, model)
        return Changed(await conversation.add_notice(f"model changed to {model}"))
    if conversation.working:
        return AskWaitOrInterrupt(retry=lambda: select_model(ctx, provider, model))
    await conversation.select(provider, model)
    with_model = f" · {model}" if model else ""
    return Changed(
        await conversation.add_notice(f"switched to {provider}{with_model} · context carried over")
    )
