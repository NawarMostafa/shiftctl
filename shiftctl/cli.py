"""CLI entry point: `shiftctl plan` and `shiftctl apply` (stdout = plan/summary, stderr = logs)."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from shiftctl import __version__
from shiftctl.client import ApiError, AuthError, TokenError, TrafficClient, read_token
from shiftctl.config import ConfigError, Issue, load_config, load_desired
from shiftctl.exit_codes import ExitCode
from shiftctl.planner import build_plan, render_plan, write_plan

# --- Argument parsing ---


def build_parser() -> argparse.ArgumentParser:
    """Build the shiftctl argument parser."""
    # Top-level parser
    parser = argparse.ArgumentParser(
        prog="shiftctl",
        description="Plan and apply multi-CDN traffic weight changes in small, health-checked steps.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    # No --token flag on purpose: the token comes only from the env var in api.token_env.
    sub = parser.add_subparsers(dest="command", required=True, metavar="{plan,apply}")

    # plan subcommand
    plan = sub.add_parser(
        "plan",
        help="validate desired state, read live records and write a plan (no writes to the API)",
    )
    plan.add_argument("--config", type=Path, required=True, help="path to shiftctl.yaml")
    plan.add_argument("--desired", type=Path, required=True, help="directory of desired-state *.yaml files")
    plan.add_argument("--out", type=Path, required=True, help="where to write plan.json")
    plan.set_defaults(handler=run_plan)

    # apply subcommand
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


# --- Subcommands ---


def report_issues(issues: Sequence[Issue]) -> None:
    """Print validation issues to stderr."""
    for issue in issues:
        print(f"error: {issue}", file=sys.stderr)
    print(f"{len(issues)} validation error(s); no plan written", file=sys.stderr)


def run_plan(args: argparse.Namespace) -> ExitCode:
    """Validate desired state, read live records, write the plan; any issue -> exit 1, no file."""
    # Load and validate shiftctl.yaml
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        report_issues(exc.issues)
        return ExitCode.INVALID

    # Load and validate desired state
    desired = load_desired(args.desired, config)
    if desired.issues:
        report_issues(desired.issues)
        return ExitCode.INVALID

    # Read every live record (retries and paging handled by the client)
    try:
        client = TrafficClient(
            config.api.base_url,
            read_token(config.api.token_env),
            timeout=config.api.timeout_seconds,
            on_retry=_print_retry,  # Phase 5: JSON logs
        )
        records = client.list_records()
    except TokenError as exc:
        print(f"error: {exc}; no plan written", file=sys.stderr)
        return ExitCode.INVALID
    except AuthError:
        print(f"error: the API rejected the token in {config.api.token_env}; no plan written", file=sys.stderr)
        return ExitCode.INVALID
    except ApiError as exc:
        print(f"error: could not read live records: {exc}; no plan written", file=sys.stderr)
        return ExitCode.INVALID

    # Compute the plan; unknown hostnames mean no plan
    plan, issues = build_plan(desired.policies, records)
    if plan is None:
        report_issues(issues)
        return ExitCode.INVALID

    # Write the file, then print the readable plan
    try:
        write_plan(plan, args.out)
    except OSError as exc:
        print(f"error: cannot write {args.out}: {exc.strerror}", file=sys.stderr)
        return ExitCode.INVALID
    print(render_plan(plan), end="")
    print(f"\nwrote {args.out}")
    return ExitCode.OK


def _print_retry(reason: str, method: str, path: str, attempt: int, delay: float) -> None:
    """Show a retry on stderr."""
    print(f"retry: {reason} on {method} {path} (attempt {attempt}), waiting {delay:.1f}s", file=sys.stderr)


def run_apply(args: argparse.Namespace) -> ExitCode:
    """Execute a reviewed plan."""
    # Phase 5
    print("shiftctl apply: not implemented yet", file=sys.stderr)
    return ExitCode.INVALID


# --- Entry point ---


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, run the subcommand, return its exit code."""
    # Parse arguments
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse exits 2 on usage errors, but 2 means "partial run" here.
        return int(ExitCode.OK) if exc.code in (0, None) else int(ExitCode.INVALID)

    # Run the chosen subcommand
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        # Phase 5: graceful signal handling.
        print("interrupted", file=sys.stderr)
        return int(ExitCode.INTERRUPTED)


if __name__ == "__main__":
    sys.exit(main())
