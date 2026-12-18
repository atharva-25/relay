import asyncio
import logging
import shlex
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from relay.core.adapters.base import ModelInfo, ProviderUnavailable
from relay.core.adapters.codex_rpc import (
    METHOD_NOT_FOUND,
    ConnectionClosedError,
    JsonRpcClient,
    RpcError,
)
from relay.core.events import (
    AgentEvent,
    AssistantMessage,
    Done,
    Error,
    ErrorKind,
    Notice,
    Provider,
    SessionStarted,
    TextDelta,
    TokenCount,
    ToolCall,
    ToolResult,
)

log = logging.getLogger(__name__)

APP_SERVER_COMMAND = ("codex", "app-server")
CLIENT_INFO = {"name": "relay", "title": "Relay", "version": "0.1.0"}
THREAD_PERMISSIONS = {"sandbox": "workspace-write", "approvalPolicy": "never"}
SUMMARY_LIMIT = 120

# Replies that refuse each server request (*ApprovalResponse.json in the app-server schema).
DENY_RESPONSES: dict[str, dict[str, Any]] = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "execCommandApproval": {"decision": "denied"},
    "applyPatchApproval": {"decision": "denied"},
}

ERROR_CODE_KINDS: dict[str, ErrorKind] = {
    "usageLimitExceeded": "rate_limit",
    "rateLimitExceeded": "rate_limit",
    "unauthorized": "auth",
}

TOOL_ITEM_TYPES = {"commandExecution", "fileChange", "mcpToolCall", "webSearch", "dynamicToolCall"}


def unwrap_shell(command: str) -> str:
    """`/bin/zsh -lc 'npm test'` → `npm test`."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    if len(argv) == 3 and argv[0].endswith("sh") and argv[1] in ("-c", "-lc"):
        return argv[2]
    return command


def one_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0][:SUMMARY_LIMIT] if lines else ""


def error_kind(error_info: object) -> ErrorKind:
    if isinstance(error_info, str):
        return ERROR_CODE_KINDS.get(error_info, "other")
    if isinstance(error_info, dict):
        # Object variants carry {"<variant>": {"httpStatusCode": ...}}.
        for detail in error_info.values():
            status = detail.get("httpStatusCode") if isinstance(detail, dict) else None
            if status == 429:
                return "rate_limit"
            if status in (401, 403):
                return "auth"
    return "other"


def read_paths(item: dict[str, Any]) -> list[str]:
    """Files a command reads, from Codex's own parse of it (`commandActions` of type read)."""
    cwd = Path(str(item.get("cwd") or ""))
    return [
        # A relative path is relative to the command's cwd; joining keeps absolute ones as-is.
        str(cwd / action["path"])
        for action in item.get("commandActions") or []
        if isinstance(action, dict) and action.get("type") == "read" and action.get("path")
    ]


def tool_call(item: dict[str, Any]) -> ToolCall:
    item_type = item["type"]
    if item_type == "commandExecution":
        command = unwrap_shell(str(item.get("command", "")))
        return ToolCall(
            call_id=item["id"],
            name="shell",
            summary=one_line(f"$ {command}"),
            input={"command": command},
            read_paths=read_paths(item),
        )
    if item_type == "fileChange":
        paths = [c["path"] for c in item.get("changes", []) if isinstance(c, dict) and "path" in c]
        return ToolCall(
            call_id=item["id"],
            name="edit",
            summary=one_line("edit " + ", ".join(paths)),
            input={"paths": paths},
            edited_paths=paths,
        )
    if item_type == "mcpToolCall":
        name = f"{item.get('server')}.{item.get('tool')}"
        arguments = item.get("arguments")
        return ToolCall(
            call_id=item["id"],
            name=name,
            summary=name,
            input=arguments if isinstance(arguments, dict) else {},
        )
    if item_type == "webSearch":
        query = str(item.get("query", ""))
        return ToolCall(
            call_id=item["id"],
            name="web_search",
            summary=one_line(f"web_search {query}"),
            input={"query": query},
        )
    tool = str(item.get("tool", item_type))
    return ToolCall(call_id=item["id"], name=tool, summary=tool)


def tool_result(item: dict[str, Any]) -> ToolResult:
    status = item.get("status")
    ok = status in (None, "completed")
    preview = ""
    match item["type"]:
        case "commandExecution":
            ok = ok and item.get("exitCode") in (None, 0)
            preview = str(item.get("aggregatedOutput") or "")
        case "fileChange":
            preview = "\n".join(
                f"{change.get('kind', {}).get('type', 'update')} {change.get('path')}"
                for change in item.get("changes", [])
                if isinstance(change, dict)
            )
        case "mcpToolCall":
            ok = ok and not item.get("error")
    if status == "declined":
        preview = "declined"
    return ToolResult(call_id=item["id"], ok=ok, output_preview=preview)


class TurnMapper:
    """Maps the app-server notifications of one turn to AgentEvents."""

    def __init__(self) -> None:
        self.finished = False
        self._turn_started = False
        self._started_tools: set[str] = set()
        self._error_kinds: set[ErrorKind] = set()
        self._usage_before: dict[str, int] | None = None
        self._total: dict[str, int] | None = None
        self._context_tokens: int | None = None
        self._context_window: int | None = None

    def map(self, method: str, params: dict[str, Any]) -> list[AgentEvent]:
        events: list[AgentEvent] = []
        for event in self._map(method, params):
            # A failed turn reports its error in an `error` notification and
            # again in turn/completed; show it once.
            if isinstance(event, Error):
                if event.kind in self._error_kinds:
                    continue
                self._error_kinds.add(event.kind)
            events.append(event)
        return events

    def _map(self, method: str, params: dict[str, Any]) -> list[AgentEvent]:
        match method:
            case "item/agentMessage/delta":
                delta = params.get("delta")
                return [TextDelta(text=delta)] if isinstance(delta, str) and delta else []
            case "item/started":
                return self._item_started(params.get("item"))
            case "item/completed":
                return self._item_completed(params.get("item"))
            case "turn/started":
                self._turn_started = True
                return []
            case "thread/tokenUsage/updated":
                self._note_usage(params.get("tokenUsage"))
                return []
            case "error":
                return self._error(params)
            case "turn/completed":
                self.finished = True
                return self._turn_completed(params.get("turn"))
        log.debug("Ignoring Codex notification %s", method)
        return []

    def _note_usage(self, usage: object) -> None:
        # `last` is the latest request, i.e. what is in the context now; `total`
        # adds up every request of the thread (see the recorded fixtures). A turn
        # can make several requests, so its usage is the growth of `total`.
        # A late update for the previous turn can arrive before this turn starts.
        if not self._turn_started or not isinstance(usage, dict):
            return
        total, last = _counts(usage.get("total")), _counts(usage.get("last"))
        if self._usage_before is None:
            self._usage_before = {key: total[key] - last.get(key, 0) for key in total}
        self._total = total
        tokens, window = last.get("totalTokens"), usage.get("modelContextWindow")
        self._context_tokens = tokens
        self._context_window = window if isinstance(window, int) else None

    def _turn_usage(self) -> dict[str, int] | None:
        if self._total is None or self._usage_before is None:
            return None
        return {key: value - self._usage_before.get(key, 0) for key, value in self._total.items()}

    def _item_started(self, item: object) -> list[AgentEvent]:
        if not _is_item(item) or item["type"] not in TOOL_ITEM_TYPES:
            return []
        self._started_tools.add(item["id"])
        return [tool_call(item)]

    def _item_completed(self, item: object) -> list[AgentEvent]:
        if not _is_item(item):
            return []
        if item["type"] == "agentMessage":
            text = item.get("text")
            return [AssistantMessage(text=text)] if isinstance(text, str) and text.strip() else []
        if item["type"] not in TOOL_ITEM_TYPES:
            return []
        events: list[AgentEvent] = []
        if item["id"] not in self._started_tools:
            events.append(tool_call(item))
        events.append(tool_result(item))
        return events

    def _error(self, params: dict[str, Any]) -> list[AgentEvent]:
        error = params.get("error")
        if params.get("willRetry") or not isinstance(error, dict):
            return []
        message = str(error.get("message") or "Codex reported an error.")
        return [Error(kind=error_kind(error.get("codexErrorInfo")), message=message)]

    def _turn_completed(self, turn: object) -> list[AgentEvent]:
        usage = self._turn_usage()
        done = Done(
            usage=usage,
            tokens=token_count(usage),
            context_tokens=self._context_tokens,
            context_window=self._context_window,
        )
        if not isinstance(turn, dict) or turn.get("status") != "failed":
            return [done]
        error = turn.get("error") if isinstance(turn.get("error"), dict) else {}
        message = str(error.get("message") or "Codex turn failed.")
        return [Error(kind=error_kind(error.get("codexErrorInfo")), message=message), done]


def token_count(usage: dict[str, int] | None) -> TokenCount | None:
    # inputTokens already includes cachedInputTokens: totalTokens = input + output.
    if not usage:
        return None
    return TokenCount(
        input=usage.get("inputTokens", 0),
        cached_input=usage.get("cachedInputTokens", 0),
        output=usage.get("outputTokens", 0),
    )


def _counts(breakdown: object) -> dict[str, int]:
    """The integer counts of a TokenUsageBreakdown."""
    if not isinstance(breakdown, dict):
        return {}
    return {key: value for key, value in breakdown.items() if isinstance(value, int)}


def _is_item(item: object) -> bool:
    return (
        isinstance(item, dict)
        and isinstance(item.get("type"), str)
        and isinstance(item.get("id"), str)
    )


def parse_models(result: object) -> list[ModelInfo]:
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        return []
    return [
        ModelInfo(
            id=item["id"],
            name=str(item.get("displayName") or item["id"]),
            description=str(item.get("description") or ""),
        )
        for item in data
        if isinstance(item, dict) and isinstance(item.get("id"), str) and not item.get("hidden")
    ]


WINDOW_NAMES = {300: "five_hour", 10_080: "seven_day"}


def parse_limits(result: object) -> dict[str, float] | None:
    """Percent used of each window in an `account/rateLimits/read` result."""
    snapshot = _dig(result, "rateLimits")
    if not isinstance(snapshot, dict):
        return None
    used = {}
    for slot in ("primary", "secondary"):
        window = snapshot.get(slot)
        if not isinstance(window, dict) or not isinstance(window.get("usedPercent"), int):
            continue
        name = WINDOW_NAMES.get(window.get("windowDurationMins"), slot)
        used[name] = float(window["usedPercent"])
    return used or None


class CodexSession:
    provider: Provider = "codex"

    def __init__(
        self, adapter: "CodexAdapter", *, cwd: Path, model: str | None, native_id: str | None
    ) -> None:
        self.native_id = native_id
        self._adapter = adapter
        self._cwd = cwd
        self._model = model
        self._thread_open = False
        self._turn_id: str | None = None
        self._interrupt_pending = False
        self._mapper: TurnMapper | None = None
        self._queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()

    async def send(self, text: str) -> AsyncIterator[AgentEvent]:
        self._mapper = TurnMapper()
        self._queue = asyncio.Queue()
        try:
            rpc = await self._adapter.connection()
            started = await self._open_thread(rpc)
            response = await rpc.request(
                "turn/start",
                {
                    "threadId": self.native_id,
                    "input": [{"type": "text", "text": text, "text_elements": []}],
                    "model": self._model,
                },
            )
            self._turn_id = self._turn_id or _dig(response, "turn", "id")
        except (RpcError, ConnectionClosedError, OSError) as exc:
            self._end_turn()
            yield Error(kind="process", message=f"Codex app-server failed: {exc}")
            return

        if started is not None:
            yield started
        if self._interrupt_pending:
            await self.interrupt()
        try:
            while (event := await self._queue.get()) is not None:
                yield event
        finally:
            self._end_turn()

    async def interrupt(self) -> None:
        if self._mapper is None:
            return
        if self._turn_id is None:
            # Esc before turn/start answered: send() interrupts once it has the id.
            self._interrupt_pending = True
            return
        self._interrupt_pending = False
        rpc = self._adapter.live_connection()
        if rpc is None:
            return
        try:
            await rpc.request(
                "turn/interrupt", {"threadId": self.native_id, "turnId": self._turn_id}
            )
        except (RpcError, ConnectionClosedError) as exc:
            # A running send() reports a dead app-server itself.
            log.warning("Codex interrupt failed: %s", exc)

    async def set_model(self, model: str) -> None:
        # turn/start takes the model for "this turn and subsequent turns".
        self._model = model

    async def close(self) -> None:
        self._adapter.forget(self)
        if not self._thread_open or self.native_id is None:
            return
        self._thread_open = False
        rpc = self._adapter.live_connection()
        if rpc is None:
            return
        try:
            await rpc.request("thread/unsubscribe", {"threadId": self.native_id})
        except (RpcError, ConnectionClosedError) as exc:
            log.debug("Codex unsubscribe failed: %s", exc)

    def deliver(self, method: str, params: dict[str, Any]) -> None:
        """Called by the adapter for each notification on this thread."""
        if self._mapper is None:
            return
        if method == "turn/started":
            self._turn_id = _dig(params, "turn", "id") or self._turn_id
        for event in self._mapper.map(method, params):
            self._queue.put_nowait(event)
        if self._mapper.finished:
            self._queue.put_nowait(None)

    def notice(self, text: str) -> None:
        if self._mapper is not None:
            self._queue.put_nowait(Notice(text=text))

    def app_server_exited(self) -> None:
        # The thread lives on disk; the next send() resumes it in a new app-server.
        self._thread_open = False
        if self._mapper is None:
            return
        self._queue.put_nowait(
            Error(kind="process", message="Codex app-server stopped unexpectedly.")
        )
        self._queue.put_nowait(None)

    async def _open_thread(self, rpc: JsonRpcClient) -> SessionStarted | None:
        if self._thread_open:
            return None
        params = {"cwd": str(self._cwd), "model": self._model, **THREAD_PERMISSIONS}
        if self.native_id is None:
            result = await rpc.request("thread/start", params)
        else:
            result = await rpc.request(
                "thread/resume", {"threadId": self.native_id, "excludeTurns": True, **params}
            )
        thread_id = _dig(result, "thread", "id")
        if not isinstance(thread_id, str):
            raise RpcError(0, "codex app-server returned no thread id")
        self._adapter.register(thread_id, self)
        self._thread_open = True
        if thread_id == self.native_id:
            return None
        self.native_id = thread_id
        model = result.get("model") if isinstance(result, dict) else None
        return SessionStarted(
            provider="codex", native_id=thread_id, model=model if isinstance(model, str) else None
        )

    def _end_turn(self) -> None:
        self._mapper = None
        self._turn_id = None
        self._interrupt_pending = False


def _dig(value: object, *keys: str) -> Any:
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


class CodexAdapter:
    """Owns the one `codex app-server` process shared by all Codex sessions."""

    provider: Provider = "codex"

    def __init__(self) -> None:
        self._rpc: JsonRpcClient | None = None
        self._sessions: dict[str, CodexSession] = {}
        self._lock = asyncio.Lock()

    async def open(self, *, cwd: Path, model: str | None, resume_id: str | None) -> CodexSession:
        # No process starts here; the first send() connects.
        return CodexSession(self, cwd=cwd, model=model, native_id=resume_id)

    async def list_models(self) -> list[ModelInfo]:
        try:
            rpc = await self.connection()
            return parse_models(await rpc.request("model/list", {}))
        except (RpcError, ConnectionClosedError, OSError) as exc:
            raise ProviderUnavailable(f"Codex app-server failed: {exc}") from exc

    async def limits_used(self) -> dict[str, float] | None:
        """Percent used of each Codex usage-limit window; reading it costs no usage."""
        try:
            rpc = await self.connection()
            return parse_limits(await rpc.request("account/rateLimits/read"))
        except (RpcError, ConnectionClosedError, OSError) as exc:
            raise ProviderUnavailable(f"Codex app-server failed: {exc}") from exc

    async def close(self) -> None:
        rpc, self._rpc = self._rpc, None
        if rpc is not None:
            await rpc.close()

    def live_connection(self) -> JsonRpcClient | None:
        """The running app-server connection, without starting one."""
        if self._rpc is None or self._rpc.closed:
            return None
        return self._rpc

    async def connection(self) -> JsonRpcClient:
        """The running app-server connection, starting the app-server if needed."""
        async with self._lock:
            if (rpc := self.live_connection()) is not None:
                return rpc
            rpc = await JsonRpcClient.spawn(
                *APP_SERVER_COMMAND,
                on_notification=self._route,
                on_request=self._answer_server_request,
                on_close=self._on_app_server_exit,
            )
            await rpc.request("initialize", {"clientInfo": CLIENT_INFO})
            await rpc.notify("initialized")
            self._rpc = rpc
            return rpc

    def register(self, thread_id: str, session: CodexSession) -> None:
        self._sessions[thread_id] = session

    def forget(self, session: CodexSession) -> None:
        self._sessions = {tid: s for tid, s in self._sessions.items() if s is not session}

    def _route(self, method: str, params: dict[str, Any]) -> None:
        session = self._sessions.get(str(params.get("threadId")))
        if session is None:
            log.debug("Ignoring Codex notification %s without a known thread", method)
            return
        session.deliver(method, params)

    async def _answer_server_request(self, method: str, params: dict[str, Any]) -> Any:
        # Threads run with approvalPolicy "never", so these should not arrive.
        session = self._sessions.get(str(params.get("threadId")))
        if session is not None:
            session.notice(f"Denied a Codex request Relay can't answer: {method}")
        if method in DENY_RESPONSES:
            return DENY_RESPONSES[method]
        raise RpcError(METHOD_NOT_FOUND, f"Relay does not handle {method}")

    def _on_app_server_exit(self) -> None:
        for session in set(self._sessions.values()):
            session.app_server_exited()
