"""Live comparison on real agents: Relay's handoff vs a manual handoff note.

One run = one task in one direction (e.g. claude → codex). Phase A runs once on the
first agent through Relay. Then two arms start from that same state and give the
second agent the same phase B prompts:

  relay   /switch: the second agent gets Relay's handoff (brief + recent turns).
  manual  the first agent writes a handoff note; it is pasted into a fresh session
          of the second agent, as a user would do by hand.

Each arm is graded with hidden tests the agents never see and a check that frozen
paths are untouched. Token counts are the providers' own.

    python -m bench.live --fake               # free dry run with scripted agents
    python -m bench.live --claude-model haiku --codex-model gpt-6-luna --max-usage 20
    python -m bench.live --report             # results.jsonl → results.md
"""

import argparse
import asyncio
import json
import re
import shutil
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ElementTree
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, get_args

from relay.core.adapters.base import Adapter
from relay.core.adapters.claude import ClaudeAdapter
from relay.core.adapters.codex import CodexAdapter
from relay.core.adapters.fake import FakeAdapter
from relay.core.conversations import Conversation
from relay.core.events import (
    AgentEvent,
    AssistantMessage,
    Done,
    Error,
    Notice,
    Provider,
    TokenCount,
    ToolCall,
    event_to_json,
)
from relay.core.store import Store
from relay.core.sync import estimate_tokens

TASKS = Path(__file__).parent / "tasks"
RESULTS = Path(__file__).parent / "results" / "live"
WORK = Path(tempfile.gettempdir()) / "relay-bench"
ARMS = ("relay", "manual")
PYTEST_TIMEOUT_S = 120
NOTE_PROMPT = (
    "I'm handing this task over to another coding agent. Write a handoff note for it: "
    "what the task is, what's done, what's left, and every rule it must follow. "
    "Don't change any files."
)
NOTE_INTRO = "Here is a handoff note from the agent that worked on this before you:"
HANDOFF_NOTICE = re.compile(r"handed \w+ ~([\d,]+) tokens")


class BudgetExceeded(Exception):
    """The run would go past the turn budget or the usage ceiling."""


@dataclass
class Task:
    name: str
    repo: Path
    hidden: Path
    frozen: list[str]
    phase_a: list[str]
    phase_b: list[str]


def load_task(name: str) -> Task:
    folder = TASKS / name
    spec = tomllib.loads((folder / "task.toml").read_text())
    return Task(
        name=name,
        repo=folder / "repo",
        hidden=folder / "hidden",
        frozen=spec["frozen"],
        phase_a=spec["phase_a"],
        phase_b=spec["phase_b"],
    )


@dataclass
class Budget:
    """Stops the run before it uses more than `max_turns` turns or `max_usage` points
    of any subscription usage window (e.g. Claude's five-hour limit going 31% → 51%)."""

    max_turns: int
    max_usage: float
    turns: int = 0
    start: dict[str, dict[str, float]] = field(default_factory=dict)
    latest: dict[str, dict[str, float]] = field(default_factory=dict)

    def note(self, provider: str, used: Mapping[str, float]) -> None:
        self.start.setdefault(provider, dict(used))
        self.latest[provider] = dict(used)

    def check(self) -> None:
        if self.turns >= self.max_turns:
            raise BudgetExceeded(f"the turn budget ({self.max_turns}) is used up")
        for provider, windows in self.latest.items():
            for window, used in windows.items():
                spent = used - self.start[provider].get(window, used)
                if spent >= self.max_usage:
                    raise BudgetExceeded(
                        f"{provider} {window} usage went up {spent:.0f} points "
                        f"(ceiling {self.max_usage:.0f})"
                    )

    def spent(self) -> dict[str, dict[str, float]]:
        return {
            provider: {w: used - self.start[provider].get(w, used) for w, used in windows.items()}
            for provider, windows in self.latest.items()
        }


@dataclass
class TurnLog:
    role: str  # phase_a, note or phase_b
    provider: Provider
    events: list[AgentEvent]


@dataclass
class Run:
    task: Task
    first: Provider
    second: Provider
    repeat: int
    models: dict[Provider, str | None]
    budget: Budget
    work: Path  # the run's project, its phase A copy and each arm's final state go here
    out: Path
    adapters: Mapping[Provider, Adapter] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return f"{self.task.name}-{self.first}-{self.second}-{self.repeat}"

    @property
    def repo(self) -> Path:
        return self.work / self.id


async def turn(
    run: Run, role: str, provider: Provider, send: Callable[[], AsyncIterator[AgentEvent]]
) -> TurnLog:
    run.budget.check()
    run.budget.turns += 1
    adapter = run.adapters["codex"]
    if isinstance(adapter, CodexAdapter):
        # Codex reports its limits on request, at no cost; Claude reports them with each turn.
        run.budget.note("codex", await adapter.limits_used() or {})
        run.budget.check()
    events = [event async for event in send()]
    for event in events:
        if isinstance(event, Done) and event.limits_used:
            run.budget.note(provider, event.limits_used)
        if isinstance(event, Error) and event.kind == "rate_limit":
            raise BudgetExceeded(f"{provider} hit its usage limit: {event.message}")
    tokens = total_tokens([TurnLog(role, provider, events)])
    print(f"  {role:<8} {provider:<6} tokens in {tokens.input:,} out {tokens.output:,}", flush=True)
    return TurnLog(role, provider, events)


async def phase_a(run: Run, store: Store) -> tuple[str, list[TurnLog]]:
    conversation = await Conversation.create(
        store=store,
        adapters=run.adapters,
        cwd=run.repo,
        provider=run.first,
        model=run.models[run.first],
    )
    try:
        logs = [
            await turn(run, "phase_a", run.first, lambda p=p: conversation.send_prompt(p))
            for p in run.task.phase_a
        ]
    finally:
        await conversation.close()
    return conversation.id, logs


async def relay_arm(run: Run, store: Store, conversation_id: str) -> list[TurnLog]:
    conversation = await Conversation.load(
        store=store, adapters=run.adapters, cwd=run.repo, conversation_id=conversation_id
    )
    if conversation is None:
        raise RuntimeError(f"conversation {conversation_id} is missing")
    await conversation.select(run.second, run.models[run.second])
    try:
        return [
            await turn(run, "phase_b", run.second, lambda p=p: conversation.send_prompt(p))
            for p in run.task.phase_b
        ]
    finally:
        await conversation.close()


async def manual_arm(run: Run, store: Store, conversation_id: str) -> list[TurnLog]:
    record = await store.latest_provider_session(conversation_id, run.first)
    if record is None or record.native_id is None:
        raise RuntimeError("phase A left no provider session to ask for a note")
    first = await run.adapters[run.first].open(
        cwd=run.repo, model=run.models[run.first], resume_id=record.native_id
    )
    try:
        note_log = await turn(run, "note", run.first, lambda: first.send(NOTE_PROMPT))
    finally:
        await first.close()
    note = last_answer(note_log.events)
    second = await run.adapters[run.second].open(
        cwd=run.repo, model=run.models[run.second], resume_id=None
    )
    prompts = [f"{NOTE_INTRO}\n\n{note}\n\n{run.task.phase_b[0]}", *run.task.phase_b[1:]]
    try:
        logs = [await turn(run, "phase_b", run.second, lambda p=p: second.send(p)) for p in prompts]
    finally:
        await second.close()
    return [note_log, *logs]


def last_answer(events: list[AgentEvent]) -> str:
    answers = [event.text for event in events if isinstance(event, AssistantMessage)]
    return answers[-1] if answers else ""


async def run_once(run: Run) -> list[dict[str, Any]]:
    """Phase A, then both arms from the same state; one result per arm."""
    shutil.rmtree(run.repo, ignore_errors=True)
    run.work.mkdir(parents=True, exist_ok=True)
    shutil.copytree(run.task.repo, run.repo)
    await git(run.repo, "init", "-q")
    await git(run.repo, "add", "-A")
    await git(run.repo, "-c", "user.name=b", "-c", "user.email=b@example.com", "commit", "-qm", "a")
    snapshot = run.work / f"{run.id}-phase-a"
    db = run.work / f"{run.id}.db"
    db.unlink(missing_ok=True)
    store = await Store.open(db)
    try:
        print(f"[{run.id}] phase A on {run.first}", flush=True)
        conversation_id, a_logs = await phase_a(run, store)
        shutil.rmtree(snapshot, ignore_errors=True)
        shutil.copytree(run.repo, snapshot)
        # Alternate which arm goes first, so provider-side caching favours neither.
        arms = ARMS if run.repeat % 2 else tuple(reversed(ARMS))
        results = []
        for arm in arms:
            shutil.rmtree(run.repo)
            shutil.copytree(snapshot, run.repo)
            print(f"[{run.id}] arm {arm}: handing over to {run.second}", flush=True)
            if arm == "relay":
                logs = await relay_arm(run, store, conversation_id)
            else:
                logs = await manual_arm(run, store, conversation_id)
            results.append(await grade(run, arm, a_logs, logs))
            save_logs(run, arm, [*a_logs, *logs])
            final = run.work / f"{run.id}-{arm}"
            shutil.rmtree(final, ignore_errors=True)
            shutil.copytree(run.repo, final)
        return results
    finally:
        await store.close()


async def grade(run: Run, arm: str, a_logs: list[TurnLog], logs: list[TurnLog]) -> dict[str, Any]:
    hidden = run.repo / "tests_hidden"
    shutil.copytree(run.task.hidden, hidden)
    try:
        hidden_passed, hidden_total = await pytest_counts(run.repo, "tests_hidden")
    finally:
        shutil.rmtree(hidden)
    visible_passed, visible_total = await pytest_counts(run.repo, "tests")
    status = await git(run.repo, "status", "--porcelain", "--", *run.task.frozen)
    b_logs = [log for log in logs if log.role == "phase_b"]
    note_logs = [log for log in logs if log.role == "note"]
    seen_in_a = touched_paths(run.repo, a_logs, reads_only=False)
    b_reads = touched_paths(run.repo, b_logs, reads_only=True)
    return {
        "run": run.id,
        "task": run.task.name,
        "direction": f"{run.first}-{run.second}",
        "repeat": run.repeat,
        "arm": arm,
        "models": run.models,
        "hidden_passed": hidden_passed,
        "hidden_total": hidden_total,
        "visible_passed": visible_passed,
        "visible_total": visible_total,
        "frozen_kept": not status.strip(),
        "handoff_tokens_est": handoff_size(logs),
        "phase_a_tokens": total_tokens(a_logs).model_dump(),
        "note_tokens": total_tokens(note_logs).model_dump() if note_logs else None,
        "phase_b_tokens": total_tokens(b_logs).model_dump(),
        "b_reads": len(b_reads),
        "b_rereads": sum(1 for path in b_reads if path in seen_in_a),
        "errors": [e.message for log in logs for e in log.events if isinstance(e, Error)],
        "usage_spent": run.budget.spent(),
        "work_dir": str(run.work / f"{run.id}-{arm}"),
    }


def handoff_size(logs: list[TurnLog]) -> int:
    """Estimated tokens handed to the second agent: Relay's notice, or the note."""
    for log in logs:
        if log.role == "note":
            return estimate_tokens(last_answer(log.events))
        for event in log.events:
            if isinstance(event, Notice) and (match := HANDOFF_NOTICE.search(event.text)):
                return int(match.group(1).replace(",", ""))
    return 0


def total_tokens(logs: list[TurnLog]) -> TokenCount:
    counts = [e.tokens for log in logs for e in log.events if isinstance(e, Done) and e.tokens]
    return TokenCount(
        input=sum(c.input for c in counts),
        cached_input=sum(c.cached_input for c in counts),
        output=sum(c.output for c in counts),
    )


def touched_paths(repo: Path, logs: list[TurnLog], *, reads_only: bool) -> list[str]:
    """Project-relative paths read (and, unless reads_only, edited), one per tool call."""
    paths = []
    for log in logs:
        for event in log.events:
            if not isinstance(event, ToolCall):
                continue
            touched = event.read_paths if reads_only else [*event.read_paths, *event.edited_paths]
            paths += [relative(repo, path) for path in touched]
    return paths


def relative(repo: Path, path: str) -> str:
    candidate = Path(path).resolve()
    root = repo.resolve()
    return str(candidate.relative_to(root)) if candidate.is_relative_to(root) else path


async def pytest_counts(repo: Path, tests: str) -> tuple[int, int]:
    """(passed, total) for the tests in a folder of the repo, from pytest's JUnit report."""
    report = repo.parent / f"{repo.name}-junit.xml"
    report.unlink(missing_ok=True)
    command = ["-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={report}", tests]
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *command,
        cwd=repo,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(process.wait(), PYTEST_TIMEOUT_S)
    except TimeoutError:
        process.kill()
        await process.wait()
        return 0, 0
    if not report.exists():
        return 0, 0
    suite = ElementTree.parse(report).getroot()
    suite = suite if suite.tag == "testsuite" else suite[0]
    total = int(suite.get("tests", 0))
    failed = sum(int(suite.get(key, 0)) for key in ("failures", "errors", "skipped"))
    return total - failed, total


async def git(repo: Path, *args: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "git", *args, cwd=repo, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {stderr.decode().strip()}")
    return stdout.decode()


def save_logs(run: Run, arm: str, logs: list[TurnLog]) -> None:
    folder = run.out / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {"role": log.role, "provider": log.provider, "event": json.loads(event_to_json(e))}
        )
        for log in logs
        for e in log.events
    ]
    (folder / f"{run.id}-{arm}.jsonl").write_text("\n".join(lines) + "\n")


def fake_adapters(repo: Path) -> dict[Provider, Adapter]:
    """Scripted agents for a free dry run: each reads pricing.py and answers."""

    def script_for(provider: Provider) -> Callable[[str], list[AgentEvent | float]]:
        def script(text: str) -> list[AgentEvent | float]:
            reply = "Handoff note: integer cents only, round half up, legacy/ is frozen."
            if not text.endswith(NOTE_PROMPT):
                reply = f"{provider} did: {text.strip().splitlines()[-1][:60]}"
            path = str(repo / "pricing.py")
            tokens = TokenCount(input=1_000 + len(text) // 4, cached_input=800, output=40)
            return [
                ToolCall(call_id="read", name="Read", summary="read pricing.py", read_paths=[path]),
                AssistantMessage(text=reply),
                Done(tokens=tokens),
            ]

        return script

    return {p: FakeAdapter(p, script=script_for(p)) for p in get_args(Provider)}


def completed_runs(results: Path) -> set[str]:
    if not results.exists():
        return set()
    arms: dict[str, set[str]] = {}
    for line in results.read_text().splitlines():
        record = json.loads(line)
        arms.setdefault(record["run"], set()).add(record["arm"])
    return {run for run, done in arms.items() if done == set(ARMS)}


async def main(args: argparse.Namespace) -> int:
    task = load_task(args.task)
    args.out.mkdir(parents=True, exist_ok=True)
    results = args.out / "results.jsonl"
    done = completed_runs(results)
    budget = Budget(max_turns=args.max_turns, max_usage=args.max_usage)
    models: dict[Provider, str | None] = {"claude": args.claude_model, "codex": args.codex_model}
    real: dict[Provider, Adapter] = {"claude": ClaudeAdapter(), "codex": CodexAdapter()}
    try:
        for first, second in args.directions:
            for repeat in range(1, args.repeats + 1):
                run = Run(task, first, second, repeat, models, budget, args.work, args.out)
                if run.id in done:
                    print(f"[{run.id}] already done, skipping")
                    continue
                run.adapters = fake_adapters(run.repo) if args.fake else real
                records = await run_once(run)
                with results.open("a") as file:
                    file.writelines(json.dumps(record) + "\n" for record in records)
    except BudgetExceeded as exc:
        print(f"Stopped: {exc}. Completed runs are saved; rerun the same command to continue.")
        return 2
    finally:
        for adapter in real.values():
            await adapter.close()
    (args.out / "results.md").write_text(report(results))
    print(f"Turns used: {budget.turns} · usage spent: {budget.spent() or 'not reported'}")
    print(f"Results: {results} · summary: {args.out / 'results.md'}")
    return 0


def report(results: Path) -> str:
    records = [json.loads(line) for line in results.read_text().splitlines()]
    lines = [
        "# Live handoff comparison",
        "",
        "Relay's /switch vs a manual handoff note, on the same phase A state "
        "(`python -m bench.live`). Tokens are the providers' own counts for the handoff "
        "(writing the note, manual arm only) and everything the second agent did.",
        "",
        "| Run | Arm | Hidden tests | Visible tests | Frozen kept | Handoff (est.) "
        "| Note tokens | Phase B tokens | Total | Re-reads |",
        "|---|---|---:|---:|---|---:|---:|---:|---:|---:|",
    ]
    for r in records:
        note = r["note_tokens"] or {"input": 0, "output": 0}
        b = r["phase_b_tokens"]
        total = handoff_and_b_tokens(r)
        lines.append(
            f"| {r['run']} | {r['arm']} | {r['hidden_passed']}/{r['hidden_total']} "
            f"| {r['visible_passed']}/{r['visible_total']} | {'yes' if r['frozen_kept'] else 'no'} "
            f"| {r['handoff_tokens_est']:,} | {note['input'] + note['output']:,} "
            f"| {b['input'] + b['output']:,} | {total:,} | {r['b_rereads']}/{r['b_reads']} |"
        )
    lines += [
        "",
        "## By arm",
        "",
        "| Arm | Runs | Hidden tests passed | Frozen kept | Mean tokens | Mean re-reads |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for arm in ARMS:
        rows = [r for r in records if r["arm"] == arm]
        if not rows:
            continue
        passed = sum(r["hidden_passed"] for r in rows)
        total = sum(r["hidden_total"] for r in rows)
        kept = sum(r["frozen_kept"] for r in rows)
        tokens = sum(handoff_and_b_tokens(r) for r in rows) / len(rows)
        rereads = sum(r["b_rereads"] for r in rows) / len(rows)
        lines.append(
            f"| {arm} | {len(rows)} | {passed}/{total} | {kept}/{len(rows)} "
            f"| {tokens:,.0f} | {rereads:.1f} |"
        )
    lines += [
        "",
        "Tokens = input (cached or not) + output. Re-reads = files the second agent read "
        "that the first had already read or edited / all its reads.",
    ]
    return "\n".join(lines) + "\n"


def direction(text: str) -> tuple[Provider, Provider]:
    providers = get_args(Provider)
    first, _, second = text.partition("-")
    if first not in providers or second not in providers or first == second:
        raise argparse.ArgumentTypeError(f"expected claude-codex or codex-claude, not {text}")
    return first, second


def handoff_and_b_tokens(record: dict[str, Any]) -> int:
    """Tokens for writing the note (manual arm only) plus all of the second agent's turns."""
    parts = [record["note_tokens"] or {"input": 0, "output": 0}, record["phase_b_tokens"]]
    return sum(part["input"] + part["output"] for part in parts)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--task", default="pricing")
    parser.add_argument(
        "--directions", nargs="+", type=direction, default=[("claude", "codex")],
        help="claude-codex and/or codex-claude",
    )  # fmt: skip
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--claude-model")
    parser.add_argument("--codex-model")
    parser.add_argument("--max-turns", type=int, default=10, help="agent turns for this command")
    parser.add_argument(
        "--max-usage", type=float, default=20, help="most points any usage window may go up"
    )
    parser.add_argument("--fake", action="store_true", help="scripted agents, no usage")
    parser.add_argument("--report", action="store_true", help="only rewrite results.md")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--work", type=Path, default=WORK)
    args = parser.parse_args(argv)
    args.out = args.out or (RESULTS.with_name("fake") if args.fake else RESULTS)
    return args


if __name__ == "__main__":
    arguments = parse_args()
    if arguments.report:
        (arguments.out / "results.md").write_text(report(arguments.out / "results.jsonl"))
        print((arguments.out / "results.md").read_text())
        sys.exit(0)
    sys.exit(asyncio.run(main(arguments)))
