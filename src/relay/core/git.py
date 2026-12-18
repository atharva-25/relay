"""Best-effort git queries. Anything that fails (no git, not a repo) gives an empty answer."""

import asyncio
import logging
import os
import shutil
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)

GIT_TIMEOUT_S = 5.0
DIFF_CONTEXT_LINES = 2


async def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str | None:
    """stdout of a git command, or None if it couldn't run or failed."""
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=cwd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        log.debug("git %s could not start: %s", args[0], exc)
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), GIT_TIMEOUT_S)
    except TimeoutError:
        process.kill()
        await process.wait()
        log.debug("git %s timed out", args[0])
        return None
    if process.returncode != 0:
        return None
    return stdout.decode(errors="replace")


async def repo_root(cwd: Path) -> Path | None:
    output = await _git(cwd, "rev-parse", "--show-toplevel")
    return Path(output.strip()) if output else None


async def project_path(cwd: Path) -> Path:
    """The git top-level of cwd if inside a repo, else cwd itself."""
    # One readlink on the current folder; not worth a thread.
    return await repo_root(cwd) or cwd.resolve()  # noqa: ASYNC240


async def diff_stat(cwd: Path) -> str:
    # Against HEAD so staged changes count too; a repo with no commits yet has
    # no HEAD, and then `status --short` alone shows its files.
    output = await _git(cwd, "diff", "--stat", "HEAD")
    return output.rstrip() if output else ""


async def status_short(cwd: Path) -> str:
    output = await _git(cwd, "status", "--short")
    return output.rstrip() if output else ""


async def uncommitted_changes(cwd: Path) -> str:
    """diff --stat and status --short together, "" when clean or not a repo."""
    parts = [part for part in (await diff_stat(cwd), await status_short(cwd)) if part]
    return "\n".join(parts)


async def snapshot(cwd: Path) -> str | None:
    """A git tree id for the working tree as it is now, untracked files included.

    Built in a temporary copy of the index, so the user's index, branches and
    history are untouched; git only gains unreachable objects, which gc prunes.
    """
    index = await _git(cwd, "rev-parse", "--git-path", "index")
    if index is None:
        return None
    # Copying the real index keeps git's stat cache, so unchanged files aren't rehashed.
    # Small local file copies; not worth a thread.
    real_index = cwd / index.strip()
    with tempfile.TemporaryDirectory() as folder:
        temp_index = Path(folder) / "index"
        if real_index.exists():  # noqa: ASYNC240
            shutil.copyfile(real_index, temp_index)
        env = {**os.environ, "GIT_INDEX_FILE": str(temp_index)}
        if await _git(cwd, "add", "-A", env=env) is None:
            return None
        tree = await _git(cwd, "write-tree", env=env)
    return tree.strip() if tree else None


def _split_z(output: str | None) -> list[str]:
    return [part for part in (output or "").split("\0") if part]


async def changed_paths(root: Path, old: str, new: str, paths: list[str]) -> list[str]:
    """Which of these repo-relative paths differ between two trees."""
    if not paths:
        return []
    return _split_z(
        await _git(root, "--literal-pathspecs", "diff", "--name-only", "-z", old, new, "--", *paths)
    )


async def file_sizes(root: Path, tree: str, paths: list[str]) -> dict[str, int]:
    """Size in bytes of each of these repo-relative paths that exists in the tree."""
    if not paths:
        return {}
    sizes = {}
    for entry in _split_z(await _git(root, "ls-tree", "-r", "-l", "-z", tree, "--", *paths)):
        meta, _, path = entry.partition("\t")
        size = meta.split()[-1]
        if size.isdigit():
            sizes[path] = int(size)
    return sizes


async def file_diff(root: Path, old: str, new: str, path: str) -> str:
    """The hunks of one file's diff between two trees, without the header lines."""
    output = await _git(
        root,
        "--literal-pathspecs",
        "diff",
        "--no-color",
        f"-U{DIFF_CONTEXT_LINES}",
        old,
        new,
        "--",
        path,
    )
    lines = (output or "").splitlines()
    first_hunk = next(
        (i for i, line in enumerate(lines) if line.startswith(("@@", "Binary files"))), len(lines)
    )
    return "\n".join(lines[first_hunk:])
