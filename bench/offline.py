"""Offline handoff benchmark: no real agents, no usage, same result on every run.

Scripted conversations run through Relay's real code (event log, sync, brief, git
snapshots) with the fake adapter. For each length it compares what the next agent
is handed by Relay with two hand-made handoffs, and checks which planted facts
each one keeps. Tokens are estimated as characters / 4 for every column alike.

    python -m bench.offline                 # writes bench/results/offline.md and .json
"""

import argparse
import asyncio
import json
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from relay.core.adapters.fake import FakeAdapter
from relay.core.conversations import Conversation
from relay.core.events import AgentEvent, AssistantMessage, Done, ToolCall, ToolResult
from relay.core.store import Store
from relay.core.sync import estimate_tokens, group_turns, render_turn

NEXT_PROMPT = "Continue."
RESULTS = Path(__file__).parent / "results"
FILES = [
    "src/invoices/importer.py",
    "src/invoices/models.py",
    "src/invoices/rounding.py",
    "src/invoices/exporter.py",
    "src/app/dates.py",
    "src/app/cli.py",
]
EVERYDAY_FILES = ["src/invoices/importer.py", "src/invoices/models.py", "src/app/dates.py"]
# Each planted fact and the text that shows a handoff kept it.
FACTS = {
    "original request": "invoice CSV importer",
    "rule (pinned in Relay)": "integer cents",
    "constraint said once": "public API of exporter.py",
    "test still failing": "test_tz.py",
    "file edited mid-way": "rounding.py",
}
EVERYDAY_TASKS = [
    "Handle empty lines in the input and report the row number of each skipped line.",
    "Rename the parse helpers so they read better and update their callers.",
    "Add validation for the currency column and a clear error message.",
    "Speed up the importer for large files; avoid reading the whole file at once.",
    "Log a summary at the end of an import: rows read, stored and skipped.",
    "Make the CLI accept a --dry-run flag that validates without storing.",
]


@dataclass
class ScriptedTurn:
    prompt: str
    events: list[AgentEvent]


@dataclass
class LengthResult:
    turns: int
    full_transcript_tokens: int
    last_turns_tokens: int
    relay_seed_tokens: int
    kept: dict[str, dict[str, bool]]  # handoff name → fact → kept
    reread_tokens: int
    relay_catch_up_tokens: int


def make_repo(root: Path) -> None:
    for index, name in enumerate(FILES):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        functions = [
            f"def step_{index}_{n}(rows):\n"
            f'    """Step {n} of the {path.stem} pipeline."""\n'
            f"    return [row for row in rows if row.get('kind') != {n}]\n"
            for n in range(40)
        ]
        path.write_text("\n\n".join(functions))
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "-c", "user.name=bench", "-c", "user.email=bench@example.com", "commit", "-qm", "x")


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def answer(text: str) -> AssistantMessage:
    detail = (
        " I kept the change small, ran the test suite afterwards and read through the"
        " surrounding code to make sure nothing else depends on the old behaviour."
        " Next I would look at error reporting, which is still uneven across modules."
    )
    return AssistantMessage(text=text + detail * 2)


def read(root: Path, name: str, call: str) -> list[AgentEvent]:
    path = str(root / name)
    return [
        ToolCall(call_id=call, name="Read", summary=f"read {name}", read_paths=[path]),
        ToolResult(call_id=call, ok=True, output_preview=(root / name).read_text()[:2000]),
    ]


def edit(root: Path, name: str, call: str) -> list[AgentEvent]:
    path = str(root / name)
    return [
        ToolCall(call_id=call, name="Edit", summary=f"edit {name}", edited_paths=[path]),
        ToolResult(call_id=call, ok=True),
    ]


def run_tests(target: str, call: str, failure: str | None = None) -> list[AgentEvent]:
    output = f"FAILED {failure} - AssertionError\n1 failed" if failure else "12 passed"
    return [
        ToolCall(call_id=call, name="Bash", summary=f"$ pytest -q {target}"),
        ToolResult(call_id=call, ok=failure is None, output_preview=output),
    ]


def script_turns(root: Path, count: int) -> list[ScriptedTurn]:
    """A conversation of `count` turns with each fact planted at a fixed point."""
    edited_at, fixed_failure_at = max(3, count * 4 // 10), max(3, count * 3 // 10)
    constraint_at, failing_from = max(4, count // 2), max(5, count * 6 // 10)
    turns = []
    for n in range(1, count + 1):
        c = f"t{n}-"
        everyday = EVERYDAY_FILES[n % len(EVERYDAY_FILES)]
        events = [*read(root, everyday, c + "read"), *edit(root, everyday, c + "edit")]
        prompt = EVERYDAY_TASKS[n % len(EVERYDAY_TASKS)]
        reply = f"Done: {prompt.lower()}"
        if n == 1:
            prompt = "Build an invoice CSV importer: parse rows, validate them, store totals."
            reply = "I added the importer with parsing, validation and storage."
        elif n == 2:
            prompt = "From now on, amounts are integer cents, never floats. Update the importer."
            reply = "The importer now stores amounts as integers."
        elif n == edited_at:
            events += [*read(root, FILES[2], c + "r2"), *edit(root, FILES[2], c + "e2")]
            prompt = "Round totals half up instead of using Python's round()."
            reply = "Totals now round half up."
        elif n == constraint_at:
            events += read(root, FILES[3], c + "r3")
            prompt = (
                "Add a JSON export next to the CSV one. Keep the public API of exporter.py "
                "unchanged; other teams import it."
            )
            reply = "I added the JSON export as a new function."
        if n == fixed_failure_at:
            events += run_tests("tests/test_importer.py", c + "f", "tests/test_importer.py::t")
        if n == fixed_failure_at + 1:
            events += run_tests("tests/test_importer.py", c + "f")
        if n >= failing_from and (n - failing_from) % 3 == 0:
            events += run_tests("tests/test_tz.py", c + "tz", "tests/test_tz.py::test_dst_boundary")
        events += [answer(reply), Done()]
        turns.append(ScriptedTurn(prompt, events))
    return turns


def scripted(turns: list[ScriptedTurn], default: AgentEvent) -> FakeAdapter:
    """A fake adapter that replies with each scripted turn's events in order, then `default`."""
    pending = [turn.events for turn in turns]

    def script(text: str) -> list[AgentEvent | float]:
        return list(pending.pop(0)) if pending else [default, Done()]

    return FakeAdapter("claude", script=script)


async def measure(count: int) -> LengthResult:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        make_repo(root)
        return await measure_in(root, count)


async def measure_in(root: Path, count: int) -> LengthResult:
    turns = script_turns(root, count)
    claude = scripted(turns, AssistantMessage(text="Picking up where you left off."))
    codex = FakeAdapter("codex", script=lambda text: [*codex_turn(root), Done()])
    store = await Store.open(":memory:")
    adapters = {"claude": claude, "codex": codex}
    try:
        conversation = await Conversation.create(
            store=store, adapters=adapters, cwd=root, provider="claude", model=None
        )
        for n, turn in enumerate(turns, start=1):
            await drain(conversation, turn.prompt)
            if n == 2:
                await conversation.pin("amounts are integer cents, never floats")
        history = group_turns(await conversation.history())
        full = "\n".join(render_turn(turn) for turn in history)
        last = "\n".join(render_turn(turn) for turn in [history[0], *history[-3:]])

        await conversation.select("codex", None)
        await drain(conversation, NEXT_PROMPT)
        seed = codex.sessions[-1].prompts[-1].removesuffix(NEXT_PROMPT)

        await conversation.select("claude", None)
        await drain(conversation, NEXT_PROMPT)
        catch_up = claude.sessions[-1].prompts[-1].removesuffix(NEXT_PROMPT)
        await conversation.close()
    finally:
        await store.close()
    handoffs = {"full transcript": full, "first + last 3 turns": last, "Relay": seed}
    return LengthResult(
        turns=count,
        full_transcript_tokens=estimate_tokens(full),
        last_turns_tokens=estimate_tokens(last),
        relay_seed_tokens=estimate_tokens(seed),
        kept={
            name: {fact: marker in text for fact, marker in FACTS.items()}
            for name, text in handoffs.items()
        },
        reread_tokens=reread_tokens(root, turns),
        relay_catch_up_tokens=estimate_tokens(catch_up),
    )


def codex_turn(root: Path) -> list[AgentEvent]:
    """The other agent changes one line of a file the first agent has read."""
    path = root / "src/app/dates.py"
    path.write_text(path.read_text().replace("Step 0 of", "First step of", 1))
    return [
        *edit(root, "src/app/dates.py", "b-edit"),
        AssistantMessage(text="I fixed the docstring in dates.py."),
    ]


async def drain(conversation: Conversation, prompt: str) -> None:
    async for _ in conversation.send_prompt(prompt):
        pass


def reread_tokens(root: Path, turns: list[ScriptedTurn]) -> int:
    """What re-reading every file the first agent had seen would cost now."""
    seen = {
        path
        for turn in turns
        for event in turn.events
        if isinstance(event, ToolCall)
        for path in [*event.read_paths, *event.edited_paths]
    }
    return sum(estimate_tokens(Path(path).read_text()) for path in seen)


def report(results: list[LengthResult]) -> str:
    lines = [
        "# Offline handoff benchmark",
        "",
        "Scripted conversations through Relay's real code path with the fake adapter "
        "(`python -m bench.offline`). Tokens are estimated as characters / 4. The full "
        "transcript is Relay's own rendering of every turn (tool calls as one line, no "
        "tool output), so a pasted chat would be larger.",
        "",
        "## Handing a conversation to the other agent",
        "",
        "| Turns | Full transcript | First + last 3 turns | Relay | Relay vs full |",
        "|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        saving = 1 - r.relay_seed_tokens / r.full_transcript_tokens
        lines.append(
            f"| {r.turns} | {r.full_transcript_tokens:,} | {r.last_turns_tokens:,} "
            f"| {r.relay_seed_tokens:,} | {saving:.0%} smaller |"
        )
    lines += ["", "## Planted facts each handoff kept", ""]
    names = list(results[0].kept)
    lines += [f"| Turns | Fact | {' | '.join(names)} |", "|---:|---|" + "---|" * len(names)]
    for r in results:
        for fact in FACTS:
            marks = " | ".join("yes" if r.kept[name][fact] else "**no**" for name in names)
            lines.append(f"| {r.turns} | {fact} | {marks} |")
    lines += [
        "",
        "The rule is a normal prompt in every handoff; in Relay it was also pinned with "
        "`/pin`, as a Relay user would.",
        "",
        "## Returning to the first agent after the other changed one file",
        "",
        "| Turns | Re-read every seen file | Relay catch-up (with diffs) |",
        "|---:|---:|---:|",
    ]
    lines += [f"| {r.turns} | {r.reread_tokens:,} | {r.relay_catch_up_tokens:,} |" for r in results]
    return "\n".join(lines) + "\n"


async def main(lengths: list[int], out: Path) -> list[LengthResult]:
    results = [await measure(count) for count in lengths]
    out.mkdir(parents=True, exist_ok=True)
    (out / "offline.json").write_text(json.dumps([asdict(r) for r in results], indent=2))
    (out / "offline.md").write_text(report(results))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--turns", type=int, nargs="+", default=[10, 40, 100])
    parser.add_argument("--out", type=Path, default=RESULTS)
    args = parser.parse_args()
    asyncio.run(main(args.turns, args.out))
    print((args.out / "offline.md").read_text())
