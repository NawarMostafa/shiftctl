"""CLI entry point: `shiftctl plan` and `shiftctl apply` (stdout = plan/summary, stderr = logs)."""

import argparse
import signal
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from types import FrameType

from shiftctl import __version__
from shiftctl.applier import Applier, exit_code, human_action_lines, render_summary
from shiftctl.client import (
    ApiError,
    AuthError,
    NotFoundError,
    StopRequested,
    TokenError,
    TrafficClient,
    read_token,
)
from shiftctl.config import ApiConfig, ConfigError, Issue, load_config, load_desired
from shiftctl.exit_codes import ExitCode
from shiftctl.observability import JsonLogger, Metrics
from shiftctl.planner import HostPlan, PlanError, build_plan, load_plan, render_plan, write_plan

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


def report_issues(issues: Sequence[Issue], what: str = "no plan written") -> None:
    """Print validation issues to stderr."""
    for issue in issues:
        print(f"error: {issue}", file=sys.stderr)
    print(f"{len(issues)} validation error(s); {what}", file=sys.stderr)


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
        client = make_client(config.api, threading.Event(), JsonLogger(), Metrics())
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


def run_apply(args: argparse.Namespace) -> ExitCode:
    """Execute a reviewed plan; pre-check failures exit 1 before any write."""
    logger, metrics, stop = JsonLogger(), Metrics(), threading.Event()

    # Pre-checks: config, plan checksum, token
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        report_issues(exc.issues, what="no changes made")
        return ExitCode.INVALID
    try:
        plan = load_plan(args.plan)
    except PlanError as exc:
        print(f"error: {exc}; no changes made", file=sys.stderr)
        return ExitCode.INVALID
    try:
        client = make_client(config.api, stop, logger, metrics)
    except TokenError as exc:
        print(f"error: {exc}; no changes made", file=sys.stderr)
        return ExitCode.INVALID

    # From here on, Ctrl-C / SIGTERM only set `stop`
    previous = _install_signal_handlers(stop, logger)
    try:
        # Pre-check the token with one read before any write
        code = _precheck(client, plan.hosts, config.api.token_env)
        if code is not None:
            return code

        # Apply every hostname
        logger.log("apply_started", plan_id=plan.plan_id, dry_run=args.dry_run, concurrency=config.concurrency)
        results = Applier(
            client,
            plan,
            config.health,
            concurrency=config.concurrency,
            stop=stop,
            logger=logger,
            metrics=metrics,
            dry_run=args.dry_run,
        ).run()

        # Summary on stdout; human action lines also on stderr
        code = exit_code(results, interrupted=stop.is_set())
        for line in human_action_lines(results):
            print(line, file=sys.stderr)
        print(render_summary(plan, results, code, args.dry_run), end="")
        logger.log("apply_finished", plan_id=plan.plan_id, exit_code=int(code))
        return code
    finally:
        _restore_signal_handlers(previous)
        if args.metrics_file:
            _write_metrics(metrics, args.metrics_file, logger)


def _precheck(client: TrafficClient, hosts: Sequence[HostPlan], token_env: str) -> ExitCode | None:
    """One read to prove the token works; returns an exit code to stop, or None to go on."""
    first = next((h for h in hosts if h.steps), None)
    if first is None:
        return None  # nothing to write
    try:
        client.get_record(first.hostname)
    except AuthError:
        print(f"error: the API rejected the token in {token_env}; no changes made", file=sys.stderr)
        return ExitCode.INVALID
    except NotFoundError:
        return None  # reported per hostname
    except StopRequested:
        return ExitCode.INTERRUPTED
    except ApiError as exc:
        print(f"error: API pre-check failed: {exc}; no changes made", file=sys.stderr)
        return ExitCode.INVALID
    return None


# --- Shared helpers ---


def make_client(api: ApiConfig, stop: threading.Event, logger: JsonLogger, metrics: Metrics) -> TrafficClient:
    """Client with the token from token_env, counting requests and logging retries."""

    def on_retry(reason: str, method: str, path: str, attempt: int, delay: float) -> None:
        metrics.retry(reason)
        logger.log(
            "retry", level="warning", reason=reason, method=method, path=path, attempt=attempt, delay_seconds=round(delay, 3)
        )

    return TrafficClient(
        api.base_url,
        read_token(api.token_env),
        timeout=api.timeout_seconds,
        stop=stop,
        on_request=metrics.api_request,
        on_retry=on_retry,
    )


SignalHandler = Callable[[int, FrameType | None], object] | int | None


def _install_signal_handlers(stop: threading.Event, logger: JsonLogger) -> dict[int, SignalHandler]:
    """SIGINT / SIGTERM set the stop event; returns the previous handlers."""

    def handle(signum: int, frame: FrameType | None) -> None:
        if not stop.is_set():
            logger.log("signal_received", level="warning", signal=signal.Signals(signum).name)
            print("stopping: no new steps will start; waiting for requests in flight", file=sys.stderr)
        stop.set()

    previous: dict[int, SignalHandler] = {}
    if threading.current_thread() is threading.main_thread():  # signals only work in the main thread
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, handle)
    return previous


def _restore_signal_handlers(previous: dict[int, SignalHandler]) -> None:
    """Put the original handlers back."""
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def _write_metrics(metrics: Metrics, path: Path, logger: JsonLogger) -> None:
    """Write the metrics file; a failure is logged, not fatal."""
    try:
        metrics.write(path)
    except OSError as exc:
        logger.log("metrics_write_failed", level="error", path=str(path), error=exc.strerror)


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
