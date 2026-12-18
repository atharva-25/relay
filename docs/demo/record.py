"""Record the README demo: drive the real Relay app (live Claude + Codex), one SVG per frame.

    .venv/bin/python docs/demo/record.py /tmp/relay-demo-frames
    python -m venv /tmp/gifenv && /tmp/gifenv/bin/pip install pillow
    /tmp/gifenv/bin/python docs/demo/make_gif.py /tmp/relay-demo-frames docs/demo.gif 2

Uses your Claude Code and Codex logins; each run spends two small turns. make_gif.py
needs Pillow and Google Chrome, which aren't Relay dependencies.
"""

import asyncio
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from textual.pilot import Pilot

from relay.config import Config
from relay.core.adapters.claude import ClaudeAdapter
from relay.core.adapters.codex import CodexAdapter
from relay.tui.app import RelayApp
from relay.tui.widgets.prompt import PromptInput

SHOP = Path(__file__).parent / "shop"
# A short path, because the app shows it in its header.
PROJECT = Path("/tmp/shop")
SIZE = (112, 34)
TURN_TIMEOUT_S = 300
POLL_S = 0.4

PROMPT_1 = "the discount test is failing, can you fix it?"
PROMPT_2 = "what was the bug? add a test for a 100% discount and run the tests"


class Recorder:
    def __init__(self, app: RelayApp, out: Path) -> None:
        self.app = app
        self.out = out
        self.frames: list[dict] = []
        self.last_svg = ""
        self.last_time = time.monotonic()

    def snap(self, kind: str, hold: float = 0.0) -> None:
        """Save the screen as a frame; `hold` is extra time to show it in the GIF."""
        svg = self.app.export_screenshot(title="relay")
        now = time.monotonic()
        if self.frames:
            self.frames[-1]["real"] = now - self.last_time
        self.last_time = now
        if svg == self.last_svg:
            self.frames[-1]["hold"] += hold
            return
        self.last_svg = svg
        path = self.out / f"{len(self.frames):04d}.svg"
        path.write_text(svg)
        self.frames.append({"file": path.name, "kind": kind, "hold": hold, "real": 0.0})

    def save(self) -> None:
        (self.out / "frames.json").write_text(json.dumps(self.frames, indent=1))


def make_project() -> None:
    shutil.rmtree(PROJECT, ignore_errors=True)
    shutil.copytree(SHOP, PROJECT)
    git = ["git", "-c", "user.name=demo", "-c", "user.email=demo@example.com"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
        subprocess.run([*git, *args], cwd=PROJECT, check=True)


async def type_text(pilot: Pilot, rec: Recorder, text: str) -> None:
    prompt = pilot.app.query_one(PromptInput)
    for end in range(1, len(text) + 1):
        prompt.value = text[:end]
        prompt.cursor_position = end
        if end % 2 == 0 or end == len(text):
            await pilot.pause(0.02)
            rec.snap("type")
    rec.snap("type", hold=0.6)
    await pilot.press("enter")


async def wait_until_idle(pilot: Pilot, rec: Recorder) -> None:
    deadline = time.monotonic() + TURN_TIMEOUT_S
    await pilot.pause(0.3)
    while any(worker.is_running for worker in pilot.app.workers):
        if time.monotonic() > deadline:
            raise TimeoutError("the agent turn took too long")
        rec.snap("work")
        await pilot.pause(POLL_S)
    await pilot.pause(0.5)
    rec.snap("work")


async def main(out: Path) -> None:
    app = RelayApp(
        cwd=PROJECT,
        config=Config(),
        adapters={"claude": ClaudeAdapter(), "codex": CodexAdapter()},
        db_path=out / "demo.db",
        provider="claude",
    )
    async with app.run_test(size=SIZE) as pilot:
        rec = Recorder(app, out)
        await pilot.pause(1.0)
        rec.snap("hold", hold=2.0)
        await type_text(pilot, rec, PROMPT_1)
        await wait_until_idle(pilot, rec)
        rec.snap("hold", hold=2.5)
        await type_text(pilot, rec, "/switch codex")
        await wait_until_idle(pilot, rec)
        rec.snap("hold", hold=2.0)
        await type_text(pilot, rec, PROMPT_2)
        await wait_until_idle(pilot, rec)
        rec.snap("hold", hold=5.0)
        rec.save()


if __name__ == "__main__":
    frames_dir = Path(sys.argv[1])
    frames_dir.mkdir(parents=True, exist_ok=True)
    make_project()
    asyncio.run(main(frames_dir))
