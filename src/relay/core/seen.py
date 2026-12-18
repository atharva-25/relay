"""Diff-only catch-up: what changed in the files a returning agent has seen.

A provider session's own events say which files it read or edited, and the
Snapshot taken when its last turn ended says what they looked like then.
"""

from dataclasses import dataclass, field
from pathlib import Path

from relay.core import git
from relay.core.events import Snapshot, ToolCall
from relay.core.store import StoredEvent

CHANGED_HEADING = "## Files you've seen that changed since your last turn"
UNCHANGED_HEADING = "## Files you've seen, unchanged since your last turn (no need to re-read)"
DIFF_MAX_CHARS = 6_000
MAX_UNCHANGED = 30


@dataclass
class SeenFiles:
    # Repo-relative path → its diff since the agent's last turn.
    changed: dict[str, str] = field(default_factory=dict)
    unchanged: list[str] = field(default_factory=list)
    # What re-reading every seen file that still exists would cost.
    reread_bytes: int = 0


def seen_paths(events: list[StoredEvent], session_id: str) -> list[str]:
    """Files the session read or edited, in first-seen order."""
    paths: dict[str, None] = {}
    for stored in events:
        if stored.provider_session_id == session_id and isinstance(stored.event, ToolCall):
            paths.update(dict.fromkeys([*stored.event.read_paths, *stored.event.edited_paths]))
    return list(paths)


def last_snapshot(events: list[StoredEvent], session_id: str) -> str | None:
    trees = [
        stored.event.tree
        for stored in events
        if stored.provider_session_id == session_id and isinstance(stored.event, Snapshot)
    ]
    return trees[-1] if trees else None


def repo_relative(paths: list[str], root: Path, cwd: Path) -> list[str]:
    """The paths inside the repo, relative to its root; the rest are dropped."""
    real_root = root.resolve()
    inside: dict[str, None] = {}
    for path in paths:
        absolute = (cwd / path).resolve()
        if absolute.is_relative_to(real_root):
            inside[str(absolute.relative_to(real_root))] = None
    return list(inside)


async def seen_files(events: list[StoredEvent], session_id: str, cwd: Path) -> SeenFiles | None:
    """None when there is nothing to compare: no earlier snapshot, no seen files, no repo."""
    old = last_snapshot(events, session_id)
    root = await git.repo_root(cwd)
    if old is None or root is None:
        return None
    paths = repo_relative(seen_paths(events, session_id), root, cwd)
    if not paths:
        return None
    now = await git.snapshot(cwd)
    if now is None:
        return None
    changed = await git.changed_paths(root, old, now, paths)
    sizes = await git.file_sizes(root, now, paths)
    diffs = {path: await git.file_diff(root, old, now, path) for path in changed}
    # Only files still in the repo count as unchanged; ignored files were never snapshotted.
    unchanged = [path for path in paths if path in sizes and path not in diffs]
    return SeenFiles(changed=diffs, unchanged=unchanged, reread_bytes=sum(sizes.values()))


def render_seen_files(seen: SeenFiles) -> str:
    sections = []
    if seen.changed:
        lines = [CHANGED_HEADING]
        remaining = DIFF_MAX_CHARS
        for path, diff in seen.changed.items():
            if diff and len(diff) <= remaining:
                lines.append(f"{path}\n{diff}")
                remaining -= len(diff)
            else:
                lines.append(f"{path} (changed; diff too large to include, re-read it)")
        sections.append("\n".join(lines))
    if seen.unchanged:
        shown = seen.unchanged[:MAX_UNCHANGED]
        more = len(seen.unchanged) - len(shown)
        names = ", ".join(shown) + (f", … and {more} more" if more else "")
        sections.append(f"{UNCHANGED_HEADING}\n{names}")
    return "\n\n".join(sections)
