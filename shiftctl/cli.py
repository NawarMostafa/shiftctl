"""Command-line entry point: ``shiftctl plan`` and ``shiftctl apply``.

stdout carries the readable plan and the final summary; stderr carries logs.
The API token is never accepted as a flag: it is read only from the
environment variable named by ``api.token_env`` in the config file.
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from shiftctl import __version__
from shiftctl.exit_codes import ExitCode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shiftctl",
        description="Plan and apply multi-CDN traffic weight changes in small, health-checked steps.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="{plan,apply}")

    plan = sub.add_parser(
        "plan",
        help="validate desired state, read live records and write a plan (no writes to the API)",
    )
    plan.add_argument("--config", type=Path, required=True, help="path to shiftctl.yaml")
    plan.add_argument("--desired", type=Path, required=True, help="directory of desired-state *.yaml files")
    plan.add_argument("--out", type=Path, required=True, help="where to write plan.json")
    plan.set_defaults(handler=run_plan)

    apply = sub.add_parser("apply", help="execute a reviewed plan step by step")
    apply.add_argument("--config", type=Path, required=True, help="path to shiftctl.yaml")
    apply.add_argument("--plan", type=Path, required=True, help="path to plan.json produced by 'shiftctl plan'")
    apply.add_argument(
        "--dry-run",
        action="store_true",
        help="check the plan against live state and print what would happen, with no writes",
    )
    apply.add_argument(
        "--metrics-file",
        type=Path,
        default=None,
        help="write Prometheus text-format metrics to this path at the end of the run",
    )
    apply.set_defaults(handler=run_apply)

    return parser


def run_plan(args: argparse.Namespace) -> ExitCode:
    """Validate desired state, read live records and write a plan. Implemented in Phases 2 and 4."""
    print("shiftctl plan: not implemented yet", file=sys.stderr)
    return ExitCode.INVALID


def run_apply(args: argparse.Namespace) -> ExitCode:
    """Execute a reviewed plan. Implemented in Phase 5."""
    print("shiftctl apply: not implemented yet", file=sys.stderr)
    return ExitCode.INVALID


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, dispatch to the subcommand and return its exit code.

    argparse usage errors exit with 2, which would collide with ExitCode.PARTIAL,
    so they are mapped to ExitCode.INVALID (bad input, no writes).
    """
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # --help / --version exit 0; any usage error is invalid input.
        return int(ExitCode.OK) if exc.code in (0, None) else int(ExitCode.INVALID)

    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        # Phase 5 replaces this with graceful signal handling during apply.
        print("interrupted", file=sys.stderr)
        return int(ExitCode.INTERRUPTED)


if __name__ == "__main__":
    sys.exit(main())
