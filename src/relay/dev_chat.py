"""Plain-terminal chat loop for trying an adapter without the TUI.

Ctrl+C interrupts the agent while it works and quits when idle; Ctrl+D quits.
"""

import argparse
import asyncio
import os
import signal
import sys
from pathlib import Path

from relay.core.adapters.base import Adapter, ProviderSession
from relay.core.adapters.claude import ClaudeAdapter
from relay.core.adapters.codex import CodexAdapter
from relay.core.events import (
    AgentEvent,
    AssistantMessage,
    Done,
    Error,
    Notice,
    Provider,
    SessionStarted,
    TextDelta,
    ToolCall,
    ToolResult,
)


class EventPrinter:
    def __init__(self) -> None:
        self._streamed = False

    def print(self, event: AgentEvent) -> None:
        match event:
            case TextDelta(text=text):
                self._streamed = True
                print(text, end="", flush=True)
            case AssistantMessage(text=text):
                # The text already arrived as deltas; just end the line.
                print() if self._streamed else print(text)
                self._streamed = False
            case ToolCall(summary=summary):
                print(f"  → {summary}")
            case ToolResult(ok=ok, output_preview=preview):
                first_line = preview.strip().splitlines()[0][:100] if preview.strip() else ""
                print(f"  {'✓' if ok else '✗'} {first_line}")
            case SessionStarted(provider=provider, native_id=native_id, model=model):
                print(f"[{provider} session {native_id} · {model}]")
            case Error(kind=kind, message=message):
                print(f"[error: {kind}] {message}")
            case Notice(text=text):
                print(f"[notice] {text}")
            case Done(cost_usd=cost):
                print(f"[done{f' · ${cost:.4f}' if cost is not None else ''}]")


async def run_turn(session: ProviderSession, text: str) -> None:
    printer = EventPrinter()
    async for event in session.send(text):
        printer.print(event)


def make_adapter(provider: Provider) -> Adapter:
    return ClaudeAdapter() if provider == "claude" else CodexAdapter()


async def chat(provider: Provider, model: str | None, resume_id: str | None) -> None:
    adapter = make_adapter(provider)
    session = await adapter.open(cwd=Path.cwd(), model=model, resume_id=resume_id)
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    turn: asyncio.Task[None] | None = None
    interrupts: set[asyncio.Task[None]] = set()

    def on_ctrl_c() -> None:
        if turn is None or turn.done():
            if main_task is not None:
                main_task.cancel()
            return
        print("\n[interrupting…]")
        task = loop.create_task(session.interrupt())
        interrupts.add(task)
        task.add_done_callback(interrupts.discard)

    # asyncio closes the pipe at EOF and leaves it non-blocking; reading a
    # duplicate keeps fd 0 open so the terminal can be restored afterwards.
    stdin_fd = sys.stdin.fileno()
    stdin_copy = os.fdopen(os.dup(stdin_fd), "rb", buffering=0)
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), stdin_copy)
    loop.add_signal_handler(signal.SIGINT, on_ctrl_c)
    print(f"Relay dev chat · {provider} · Ctrl+C interrupts / quits, Ctrl+D quits")
    try:
        while True:
            print("\nyou> ", end="", flush=True)
            line = await reader.readline()
            if not line:
                break
            text = line.decode().strip()
            if not text:
                continue
            turn = loop.create_task(run_turn(session, text))
            await turn
    except asyncio.CancelledError:
        print()
    finally:
        loop.remove_signal_handler(signal.SIGINT)
        await session.close()
        await adapter.close()
        os.set_blocking(stdin_fd, True)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m relay.dev_chat", description=__doc__)
    parser.add_argument("--provider", choices=["claude", "codex"], default="claude")
    parser.add_argument("--model", help="model to start with, e.g. sonnet")
    parser.add_argument(
        "--resume", metavar="SESSION_ID", help="resume a Claude session / Codex thread"
    )
    args = parser.parse_args()
    asyncio.run(chat(args.provider, args.model, args.resume))


if __name__ == "__main__":
    main()
