"""Asyncio JSON-RPC client for `codex app-server` over stdio.

The app-server speaks newline-delimited JSON-RPC without the "jsonrpc"
field (see JSONRPCRequest.json in the schema from `codex app-server generate-json-schema`).
"""

import asyncio
import itertools
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

log = logging.getLogger(__name__)

NotificationHandler = Callable[[str, dict[str, Any]], None]
RequestHandler = Callable[[str, dict[str, Any]], Awaitable[Any]]
CloseHandler = Callable[[], None]

METHOD_NOT_FOUND = -32601
# Thread snapshots and command output can make single lines large.
LINE_LIMIT_BYTES = 16 * 1024 * 1024
SHUTDOWN_TIMEOUT_S = 5.0


class RpcError(Exception):
    """An error response from the other side."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"{message} (code {code})")
        self.code = code
        self.message = message
        self.data = data


class ConnectionClosedError(Exception):
    """The app-server exited or closed its output."""


class Writer(Protocol):
    def write(self, data: bytes) -> None: ...
    async def drain(self) -> None: ...
    def close(self) -> None: ...


class Process(Protocol):
    @property
    def stdin(self) -> Writer: ...
    @property
    def stdout(self) -> asyncio.StreamReader: ...
    @property
    def stderr(self) -> asyncio.StreamReader | None: ...
    @property
    def returncode(self) -> int | None: ...
    async def wait(self) -> int: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


class JsonRpcClient:
    def __init__(
        self,
        process: Process,
        *,
        on_notification: NotificationHandler,
        on_request: RequestHandler,
        on_close: CloseHandler,
    ) -> None:
        self.closed = False
        self._process = process
        self._on_notification = on_notification
        self._on_request = on_request
        self._on_close = on_close
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._spawn(self._read_loop())
        if process.stderr is not None:
            self._spawn(self._log_stderr(process.stderr))

    @classmethod
    async def spawn(
        cls,
        *command: str,
        on_notification: NotificationHandler,
        on_request: RequestHandler,
        on_close: CloseHandler,
    ) -> "JsonRpcClient":
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=LINE_LIMIT_BYTES,
        )
        return cls(
            process,  # type: ignore[arg-type]  # asyncio types stdin/stdout as optional
            on_notification=on_notification,
            on_request=on_request,
            on_close=on_close,
        )

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if self.closed:
            raise ConnectionClosedError("codex app-server is not running")
        request_id = next(self._ids)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send({"id": request_id, "method": method, "params": params or {}})
            return await future
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"method": method}
        if params is not None:
            message["params"] = params
        await self._send(message)

    async def close(self) -> None:
        """Close stdin, wait for the process to exit, then terminate or kill it."""
        self._process.stdin.close()
        if not await self._wait_for_exit():
            self._process.terminate()
            if not await self._wait_for_exit():
                self._process.kill()
                await self._process.wait()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._mark_closed()

    async def _wait_for_exit(self) -> bool:
        try:
            await asyncio.wait_for(self._process.wait(), SHUTDOWN_TIMEOUT_S)
        except TimeoutError:
            return False
        return True

    async def _send(self, message: dict[str, Any]) -> None:
        try:
            self._process.stdin.write(json.dumps(message).encode() + b"\n")
            await self._process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise ConnectionClosedError("codex app-server closed its input") from exc

    async def _read_loop(self) -> None:
        try:
            while line := await self._process.stdout.readline():
                self._dispatch(line)
        except ValueError as exc:
            # StreamReader raises ValueError when a line exceeds LINE_LIMIT_BYTES.
            log.error("Stopped reading codex app-server output: %s", exc)
        finally:
            self._mark_closed()

    def _dispatch(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            log.warning("Ignoring non-JSON line from codex app-server: %r", line[:200])
            return
        if not isinstance(message, dict):
            log.warning("Ignoring non-object message from codex app-server: %r", line[:200])
            return

        method = message.get("method")
        if not isinstance(method, str):
            self._resolve(message)
            return
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if "id" not in message:
            self._on_notification(method, params)
            return
        self._spawn(self._answer(message["id"], method, params))

    def _resolve(self, message: dict[str, Any]) -> None:
        future = self._pending.get(message.get("id"))  # type: ignore[arg-type]
        if future is None or future.done():
            log.debug("Ignoring response for unknown request: %r", message.get("id"))
            return
        error = message.get("error")
        if isinstance(error, dict):
            future.set_exception(
                RpcError(
                    int(error.get("code", 0)), str(error.get("message", "")), error.get("data")
                )
            )
            return
        future.set_result(message.get("result"))

    async def _answer(self, request_id: Any, method: str, params: dict[str, Any]) -> None:
        try:
            result = await self._on_request(method, params)
            response: dict[str, Any] = {"id": request_id, "result": result}
        except RpcError as exc:
            response = {"id": request_id, "error": {"code": exc.code, "message": exc.message}}
        try:
            await self._send(response)
        except ConnectionClosedError:
            log.debug("Could not answer %s: app-server is gone", method)

    async def _log_stderr(self, stderr: asyncio.StreamReader) -> None:
        while line := await stderr.readline():
            log.debug("codex app-server: %s", line.decode(errors="replace").rstrip())

    def _mark_closed(self) -> None:
        if self.closed:
            return
        self.closed = True
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionClosedError("codex app-server exited"))
        self._on_close()

    def _spawn(self, coroutine: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
