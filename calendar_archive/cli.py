"""Command-line interface."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .archive import synchronize


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Merge iCalendar feeds into an append-only archive."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    sync = subparsers.add_parser("sync", help="fetch, merge, and publish feeds")
    sync.add_argument("--config", type=Path, default=Path("sources.json"))
    sync.add_argument("--state", type=Path, default=Path("data/archive.json"))
    sync.add_argument("--output", type=Path, default=Path("public/conference-dates.ics"))
    sync.add_argument("--timeout", type=int, default=30)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "sync":
        changes, errors = synchronize(
            config_path=args.config,
            state_path=args.state,
            output_path=args.output,
            timeout=args.timeout,
        )
        print(f"sync completed: {changes} archived change(s)")
        if errors:
            for error in errors:
                print(f"source error: {error}", file=sys.stderr)
            return 2
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
