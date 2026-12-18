"""Shared project memory: facts in AGENTS.md that both agents read.

Codex reads AGENTS.md itself; Claude reads it through an `@AGENTS.md` import in CLAUDE.md.
Relay only writes between its own markers in AGENTS.md; the rest of the file is the user's.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

START = "<!-- relay:memory -->"
END = "<!-- /relay:memory -->"
IMPORT_LINE = "@AGENTS.md"


class MemorySectionError(Exception):
    """AGENTS.md has Relay's opening marker without its closing one."""


@dataclass
class Saved:
    added: list[str]
    # What happened to CLAUDE.md to make it import AGENTS.md; None if it already did.
    claude_md: Literal["created", "updated"] | None


def add_to_section(text: str, lines: list[str]) -> tuple[str, list[str]]:
    """Add each line as a bullet to Relay's section; returns the new text and the lines added."""
    before, start, rest = text.partition(START)
    body, end, after = rest.partition(END)
    if start and not end:
        raise MemorySectionError(f"AGENTS.md has {START} without {END}; fix it by hand.")
    existing = body.splitlines()
    added = [line for line in dict.fromkeys(lines) if f"- {line}" not in existing]
    if not added:
        return text, []
    bullets = "".join(f"- {line}\n" for line in added)
    if start:
        return f"{before}{START}{body.rstrip('\n')}\n{bullets}{END}{after}", added
    return _append_block(text, f"{START}\n{bullets}{END}\n"), added


def with_import(text: str) -> str | None:
    """CLAUDE.md text with the `@AGENTS.md` import added, or None if it's already there."""
    if IMPORT_LINE in (line.strip() for line in text.splitlines()):
        return None
    return _append_block(text, f"{IMPORT_LINE}\n")


def remember(project: Path, lines: list[str]) -> Saved:
    """Save lines in the project's AGENTS.md and make sure CLAUDE.md imports it."""
    # Two small files: plain blocking I/O is quicker than any async detour.
    agents = project / "AGENTS.md"
    text, added = add_to_section(_read(agents), lines)
    if added:
        agents.write_text(text, encoding="utf-8")
    claude = project / "CLAUDE.md"
    existed = claude.exists()
    imported = with_import(_read(claude))
    if imported is None:
        return Saved(added, None)
    claude.write_text(imported, encoding="utf-8")
    return Saved(added, "updated" if existed else "created")


def _append_block(text: str, block: str) -> str:
    if not text.strip():
        return block
    return f"{text.rstrip('\n')}\n\n{block}"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
