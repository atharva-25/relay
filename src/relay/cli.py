import argparse
import logging
import sys
from pathlib import Path

import platformdirs

from relay.config import ConfigError, load_config
from relay.core.adapters.claude import ClaudeAdapter
from relay.core.adapters.codex import CodexAdapter
from relay.core.store import default_db_path
from relay.tui.app import RelayApp


def log_path() -> Path:
    return Path(platformdirs.user_log_dir("relay")) / "relay.log"


def setup_logging() -> None:
    # The TUI owns the terminal, so warnings and tracebacks go to a file.
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=path, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="relay",
        description="One terminal chat interface for Claude Code and Codex.",
    )
    parser.add_argument(
        "--provider", choices=["claude", "codex"], help="provider to start with (default: config)"
    )
    args = parser.parse_args(argv)
    setup_logging()
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"relay: {exc}", file=sys.stderr)
        return 1
    app = RelayApp(
        cwd=Path.cwd(),
        config=config,
        adapters={"claude": ClaudeAdapter(), "codex": CodexAdapter()},
        db_path=default_db_path(),
        provider=args.provider or config.default_provider,
    )
    app.run()
    return 0
