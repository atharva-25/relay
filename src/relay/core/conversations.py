"""A conversation: Relay's event log plus the provider sessions that cache it."""

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from relay.core import git
from relay.core.adapters.base import Adapter, ProviderSession
from relay.core.brief import Brief, build_brief
from relay.core.events import (
    AgentEvent,
    Done,
    Error,
    Notice,
    Pin,
    Provider,
    SessionStarted,
    Snapshot,
    Unpin,
    UserMessage,
    is_stored,
)
from relay.core.guard import (
    DEFAULT_REFRESH_PERCENT,
    LoopWatch,
    context_percent,
    refresh_notice,
    stuck_notice,
)
from relay.core.seen import SeenFiles, seen_files
from relay.core.store import ConversationRecord, ProviderSessionRecord, Store, StoredEvent
from relay.core.sync import (
    CHARS_PER_TOKEN,
    DEFAULT_SEED_TOKEN_BUDGET,
    estimate_tokens,
    group_turns,
    render_context,
)

TITLE_CHARS = 60


def handoff_notice(
    provider: Provider, context: str, turn_count: int, seen: SeenFiles | None = None
) -> str:
    tokens = estimate_tokens(context)
    if turn_count == 0:
        text = f"handed {provider} the updated brief (~{tokens:,} tokens)"
    else:
        turns = "turn" if turn_count == 1 else "turns"
        text = f"handed {provider} ~{tokens:,} tokens of context covering {turn_count} {turns}"
    if seen is None or not (seen.changed or seen.unchanged):
        return text
    files = "file" if len(seen.changed) == 1 else "files"
    reread = seen.reread_bytes // CHARS_PER_TOKEN
    return (
        f"{text} · diffs for {len(seen.changed)} seen {files}, {len(seen.unchanged)} unchanged "
        f"(~{reread:,} tokens if re-read)"
    )


def make_title(prompt: str) -> str:
    """The first line of the first prompt, trimmed to about 60 characters."""
    line = " ".join(prompt.strip().splitlines()[0].split()) if prompt.strip() else "Untitled"
    return line if len(line) <= TITLE_CHARS else line[: TITLE_CHARS - 1].rstrip() + "…"


@dataclass
class LiveSession:
    record: ProviderSessionRecord
    session: ProviderSession
    # Opened with a stored native id that hasn't answered yet in this run.
    unconfirmed_resume: bool


class Conversation:
    def __init__(
        self,
        *,
        store: Store,
        record: ConversationRecord,
        adapters: Mapping[Provider, Adapter],
        cwd: Path,
        seed_token_budget: int = DEFAULT_SEED_TOKEN_BUDGET,
        refresh_at_percent: int = DEFAULT_REFRESH_PERCENT,
    ) -> None:
        self.record = record
        self._store = store
        self._adapters = adapters
        self._cwd = cwd
        self._seed_token_budget = seed_token_budget
        self._refresh_at_percent = refresh_at_percent
        self._live: dict[Provider, LiveSession] = {}
        # Context fill per provider, as of its session's last turn in this run.
        self.context_fill: dict[Provider, int] = {}
        self._compact_requested: set[Provider] = set()
        self.working = False
        self._interrupt_requested = False
        # The session whose reply is streaming, once it has sent its first event.
        self._replying: LiveSession | None = None

    @classmethod
    async def create(
        cls,
        *,
        store: Store,
        adapters: Mapping[Provider, Adapter],
        cwd: Path,
        provider: Provider,
        model: str | None,
        seed_token_budget: int = DEFAULT_SEED_TOKEN_BUDGET,
        refresh_at_percent: int = DEFAULT_REFRESH_PERCENT,
    ) -> "Conversation":
        project = await git.project_path(cwd)
        record = await store.create_conversation(
            project_path=str(project), provider=provider, model=model
        )
        return cls(
            store=store,
            record=record,
            adapters=adapters,
            cwd=cwd,
            seed_token_budget=seed_token_budget,
            refresh_at_percent=refresh_at_percent,
        )

    @classmethod
    async def load(
        cls,
        *,
        store: Store,
        adapters: Mapping[Provider, Adapter],
        cwd: Path,
        conversation_id: str,
        seed_token_budget: int = DEFAULT_SEED_TOKEN_BUDGET,
        refresh_at_percent: int = DEFAULT_REFRESH_PERCENT,
    ) -> "Conversation | None":
        """Reopen a saved conversation; its provider sessions reconnect on the next prompt."""
        record = await store.get_conversation(conversation_id)
        if record is None:
            return None
        return cls(
            store=store,
            record=record,
            adapters=adapters,
            cwd=cwd,
            seed_token_budget=seed_token_budget,
            refresh_at_percent=refresh_at_percent,
        )

    @property
    def id(self) -> str:
        return self.record.id

    async def history(self) -> list[StoredEvent]:
        return await self._store.events(self.id)

    async def session_for(self, provider: Provider) -> LiveSession:
        """The provider's session in this conversation: reused, resumed or new."""
        if (live := self._live.get(provider)) is not None:
            return live
        record = await self._store.latest_provider_session(self.id, provider)
        if record is None:
            record = await self._store.create_provider_session(
                conversation_id=self.id, provider=provider, model=self.record.model
            )
        return await self._open(record)

    async def send_prompt(self, text: str) -> AsyncIterator[AgentEvent]:
        """Store the prompt, sync the current provider's session, and stream its reply."""
        self.working = True
        try:
            user = await self._store.append_event(self.id, UserMessage(text=text))
            if self.record.title is None:
                self.record.title = make_title(text)
                await self._store.update_conversation(self.record)
            yield user.event

            live = await self.session_for(self.record.provider)
            live, refreshed = await self._refreshed(live)
            if refreshed is not None:
                yield refreshed
            context, handoff = await self._context_for(live, user.id)
            if handoff is not None:
                yield handoff
            replies = live.session.send(context + text)
            first = await anext(replies, None)
            if live.unconfirmed_resume and isinstance(first, Error) and first.kind == "process":
                # §4: a lost or unresumable session is replaced and gets a full seed.
                # Both adapters end the reply right after a process error.
                live = await self._replace(live)
                yield await self.add_notice(
                    f"Couldn't resume the earlier {live.record.provider} session; "
                    "started a new one with the conversation so far."
                )
                context, handoff = await self._context_for(live, user.id)
                if handoff is not None:
                    yield handoff
                replies = live.session.send(context + text)
                first = await anext(replies, None)
            live.unconfirmed_resume = False
            self._replying = live
            if self._interrupt_requested and first is not None:
                await live.session.interrupt()

            watch = LoopWatch()
            try:
                async for event in _prepend(first, replies):
                    await self._record(live, event)
                    yield event
                    if (summary := watch.stuck_on(event)) is not None:
                        await live.session.interrupt()
                        yield await self.add_notice(stuck_notice(live.record.provider, summary))
            finally:
                await self._snapshot(live)
                live.record.last_seen_event_id = await self._store.latest_event_id(self.id)
                await self._store.update_provider_session(live.record)
        finally:
            self.working = False
            self._interrupt_requested = False
            self._replying = None

    async def interrupt(self) -> None:
        """Ask the agent to stop the turn in progress; its reply then ends.

        Before the session has replied at all (still connecting), the adapters
        have no turn to interrupt yet, so the request waits for its first event.
        """
        if not self.working:
            return
        self._interrupt_requested = True
        if self._replying is not None:
            await self._replying.session.interrupt()

    async def select(self, provider: Provider, model: str | None) -> None:
        """Make this provider and model the current choice (§4.2).

        The provider's session keeps its own memory: a model change is applied to
        it directly, and a switched-to provider only gets a catch-up on the next prompt.
        """
        self.record.provider = provider
        self.record.model = model
        await self._store.update_conversation(self.record)
        live = self._live.get(provider)
        session_record = (
            live.record if live else await self._store.latest_provider_session(self.id, provider)
        )
        if model is None or session_record is None or session_record.model == model:
            return
        session_record.model = model
        await self._store.update_provider_session(session_record)
        if live is not None:
            await live.session.set_model(model)

    async def last_model(self, provider: Provider) -> str | None:
        """The model this conversation last used with the provider, if it used it."""
        if (live := self._live.get(provider)) is not None:
            return live.record.model
        record = await self._store.latest_provider_session(self.id, provider)
        return record.model if record else None

    async def request_compact(self) -> bool:
        """Start the current provider afresh from the brief on the next prompt.

        False when there is no session to compact yet.
        """
        provider = self.record.provider
        if provider not in self._live and not await self._store.latest_provider_session(
            self.id, provider
        ):
            return False
        self._compact_requested.add(provider)
        return True

    async def add_notice(self, text: str) -> Notice:
        notice = Notice(text=text)
        await self._store.append_event(self.id, notice)
        return notice

    async def brief(self) -> Brief:
        return build_brief(await self.history(), self._cwd)

    async def pin(self, text: str) -> Pin:
        pin = Pin(text=text)
        await self._store.append_event(self.id, pin)
        return pin

    async def unpin(self, text: str) -> Unpin:
        unpin = Unpin(text=text)
        await self._store.append_event(self.id, unpin)
        return unpin

    async def close(self) -> None:
        for live in self._live.values():
            await live.session.close()
        self._live.clear()

    async def _open(self, record: ProviderSessionRecord) -> LiveSession:
        session = await self._adapters[record.provider].open(
            cwd=self._cwd, model=self.record.model, resume_id=record.native_id
        )
        live = LiveSession(record, session, unconfirmed_resume=record.native_id is not None)
        self._live[record.provider] = live
        return live

    async def _replace(self, live: LiveSession) -> LiveSession:
        await live.session.close()
        record = await self._store.create_provider_session(
            conversation_id=self.id, provider=live.record.provider, model=self.record.model
        )
        return await self._open(record)

    async def _context_for(
        self, live: LiveSession, user_event_id: int
    ) -> tuple[str, Notice | None]:
        """What this session hasn't seen yet, and a notice saying how much was handed over."""
        missed = await self._store.events(
            self.id,
            after_id=live.record.last_seen_event_id,
            before_id=user_event_id,
            exclude_session_id=live.record.id,
        )
        if not missed:
            return "", None
        history = await self._store.events(self.id, before_id=user_event_id)
        first_time = live.record.last_seen_event_id == 0
        # A new session has seen no files; a returning one gets diffs instead of re-reads.
        seen = None if first_time else await seen_files(history, live.record.id, self._cwd)
        context = render_context(
            missed,
            first_time=first_time,
            uncommitted=await git.uncommitted_changes(self._cwd),
            budget_tokens=self._seed_token_budget,
            brief=build_brief(history, self._cwd),
            seen=seen,
        )
        if not context:
            return "", None
        text = handoff_notice(live.record.provider, context, len(group_turns(missed)), seen)
        return context, await self.add_notice(text)

    async def _refreshed(self, live: LiveSession) -> tuple[LiveSession, Notice | None]:
        """A fresh session (seeded from the brief) once the context is too full or on /compact."""
        provider = live.record.provider
        percent = self.context_fill.get(provider)
        requested = provider in self._compact_requested
        if not requested and (percent is None or percent < self._refresh_at_percent):
            return live, None
        self._compact_requested.discard(provider)
        self.context_fill.pop(provider, None)
        notice = await self.add_notice(refresh_notice(provider, None if requested else percent))
        return await self._replace(live), notice

    async def _snapshot(self, live: LiveSession) -> None:
        """Remember the working tree as this session leaves it, for its next catch-up."""
        tree = await git.snapshot(self._cwd)
        if tree is not None:
            await self._store.append_event(self.id, Snapshot(tree=tree), live.record.id)

    async def _record(self, live: LiveSession, event: AgentEvent) -> None:
        if isinstance(event, Done) and (percent := context_percent(event)) is not None:
            self.context_fill[live.record.provider] = percent
        if isinstance(event, SessionStarted):
            live.record.native_id = event.native_id
            live.record.model = event.model or live.record.model
            await self._store.update_provider_session(live.record)
        if is_stored(event):
            await self._store.append_event(self.id, event, live.record.id)


async def _prepend(
    first: AgentEvent | None, rest: AsyncIterator[AgentEvent]
) -> AsyncIterator[AgentEvent]:
    if first is not None:
        yield first
    async for event in rest:
        yield event
