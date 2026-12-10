"""Apply a plan: version check, stepped writes, soak, health gate and rollback."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from enum import StrEnum

from shiftctl.client import (
    ApiError,
    ConflictError,
    NotFoundError,
    Record,
    StopRequested,
    TrafficClient,
    WriteOutcomeUnknown,
)
from shiftctl.config import HealthConfig
from shiftctl.exit_codes import ExitCode
from shiftctl.health import evaluate_health
from shiftctl.observability import JsonLogger, Metrics
from shiftctl.planner import HostPlan, Plan, Weights, format_weights


class Outcome(StrEnum):
    """Final result for one hostname."""

    SUCCEEDED = "succeeded"
    UNCHANGED = "unchanged"
    ALREADY_APPLIED = "already_applied"
    WOULD_APPLY = "would_apply"  # dry run only
    CONFLICT = "conflict"
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"  # could not start; nothing written
    NEEDS_PERSON = "needs_person"
    INTERRUPTED = "interrupted"


EXIT_CODES = {
    Outcome.SUCCEEDED: ExitCode.OK,
    Outcome.UNCHANGED: ExitCode.OK,
    Outcome.ALREADY_APPLIED: ExitCode.OK,
    Outcome.WOULD_APPLY: ExitCode.OK,
    Outcome.CONFLICT: ExitCode.PARTIAL,
    Outcome.ROLLED_BACK: ExitCode.PARTIAL,
    Outcome.FAILED: ExitCode.PARTIAL,
    Outcome.NEEDS_PERSON: ExitCode.NEEDS_PERSON,
    Outcome.INTERRUPTED: ExitCode.INTERRUPTED,
}


@dataclass(frozen=True)
class HostResult:
    """What happened to one hostname, with its last known weights."""

    hostname: str
    outcome: Outcome
    weights: Weights  # last known live weights
    start: Weights
    detail: str = ""


class Applier:
    """Runs a plan with bounded concurrency; steps for one hostname run strictly in order."""

    def __init__(
        self,
        client: TrafficClient,
        plan: Plan,
        health: HealthConfig,
        *,
        concurrency: int,
        stop: threading.Event,
        logger: JsonLogger,
        metrics: Metrics,
        dry_run: bool = False,
    ) -> None:
        self._client = client
        self._plan = plan
        self._health = health
        self._concurrency = concurrency
        self._stop = stop
        self._log = logger
        self._metrics = metrics
        self._dry_run = dry_run

    def run(self) -> list[HostResult]:
        """Apply every hostname; one failure never stops the others."""
        with ThreadPoolExecutor(max_workers=self._concurrency, thread_name_prefix="shiftctl") as pool:
            futures = [pool.submit(self._apply_one, host) for host in self._plan.hosts]
            # Poll so the main thread stays free to handle signals
            while not all(f.done() for f in futures):
                wait(futures, timeout=0.2)
        return [f.result() for f in futures]

    # --- Per hostname ---

    def _apply_one(self, host: HostPlan) -> HostResult:
        """Apply one hostname, then log and count its outcome."""
        with self._log.context(hostname=host.hostname):
            try:
                result = self._apply_host(host)
            except Exception as exc:  # a bug must not stop the other hostnames
                self._log.log("unexpected_error", level="error", error=repr(exc))
                result = self._result(host, Outcome.NEEDS_PERSON, host.start, f"unexpected error: {exc!r}")
            self._metrics.hostname_result(result.outcome)
            self._log.log(
                "hostname_result",
                level="error" if result.outcome == Outcome.NEEDS_PERSON else "info",
                outcome=str(result.outcome),
                weights=result.weights,
                detail=result.detail,
            )
            return result

    def _apply_host(self, host: HostPlan) -> HostResult:
        """Version check, then steps (or a dry-run report)."""
        # Nothing to do
        if not host.steps:
            return self._result(host, Outcome.UNCHANGED, host.start, "no change in plan")
        if self._stop.is_set():
            return self._result(host, Outcome.INTERRUPTED, host.start, "not started (weights as planned)")

        # Read the live record
        try:
            record = self._client.get_record(host.hostname)
            etag = _require_etag(record)
        except NotFoundError:
            self._log.log("record_missing", level="error")
            return self._result(host, Outcome.NEEDS_PERSON, host.start, "record no longer exists")
        except StopRequested:
            return self._result(host, Outcome.INTERRUPTED, host.start, "not started (weights as planned)")
        except ApiError as exc:
            self._log.log("read_failed", level="error", error=str(exc))
            return self._result(host, Outcome.FAILED, host.start, f"could not read record; nothing written: {exc}")

        # Version check: already applied, or changed since planning
        if _same(record.weights, host.target):
            return self._result(host, Outcome.ALREADY_APPLIED, record.weights, "live weights already equal target")
        if record.version != host.version:
            detail = f"version {record.version} != planned {host.version} (last change by {record.updated_by})"
            self._log.log("version_conflict", level="warning", version=record.version, planned=host.version)
            return self._result(host, Outcome.CONFLICT, record.weights, detail)

        # Dry run stops here: report what would happen
        if self._dry_run:
            return self._result(
                host, Outcome.WOULD_APPLY, record.weights, f"would write {len(host.steps)} step(s) from version {host.version}"
            )
        return self._run_steps(host, record.weights, etag)

    def _run_steps(self, host: HostPlan, current: Weights, etag: str) -> HostResult:
        """Write each step, soak, check health; roll back on failure."""
        for n, step in enumerate(host.steps, start=1):
            # No new steps after a signal
            if self._stop.is_set():
                return self._result(host, Outcome.INTERRUPTED, current, f"stopped before step {n}")

            change_id = f"{self._plan.plan_id}/{host.hostname}/step-{n}"
            with self._log.context(step=n, change_id=change_id):
                started = time.monotonic()

                # Write the step (If-Match = our last known ETag)
                try:
                    written = self._client.put_record(host.hostname, step, change_id, etag)
                    etag = _require_etag(written)
                except ConflictError as exc:
                    weights = exc.current.weights if exc.current else current
                    by = exc.current.updated_by if exc.current else "unknown"
                    self._log.log("write_conflict", level="warning", updated_by=by)
                    return self._result(host, Outcome.CONFLICT, weights, f"412 at step {n}: changed by {by}; not overwritten")
                except WriteOutcomeUnknown:
                    detail = f"stopped before confirming step {n}: it may have landed, check the record"
                    self._log.log("write_unconfirmed", level="error", detail=detail)
                    return self._result(host, Outcome.INTERRUPTED, current, detail)
                except StopRequested:
                    return self._result(host, Outcome.INTERRUPTED, current, f"stopped before step {n} was sent")
                except ApiError as exc:
                    self._log.log("write_failed", level="error", error=str(exc))
                    return self._rollback(host, current, etag, f"write of step {n} failed: {exc}")
                current = written.weights
                self._log.log("step_written", weights=step, version=written.version)

                # Soak, then read health
                if self._stop.wait(self._health.soak_seconds):
                    return self._result(host, Outcome.INTERRUPTED, current, f"stopped during soak after step {n}")
                try:
                    stats = self._client.get_health(host.hostname)
                except StopRequested:
                    return self._result(host, Outcome.INTERRUPTED, current, f"stopped before health check of step {n}")
                except ApiError as exc:
                    self._log.log("health_unavailable", level="error", error=str(exc))
                    return self._rollback(host, current, etag, f"no health data after step {n}: {exc}")

                # Health gate
                decision = evaluate_health(step, stats, self._health.max_error_ratio, self._health.min_requests)
                self._log.log(
                    "health_decision",
                    level="info" if decision.passed else "warning",
                    passed=decision.passed,
                    cdns={
                        v.cdn: {"weight": v.weight, "requests": v.requests, "errors_5xx": v.errors_5xx, "status": v.status}
                        for v in decision.verdicts
                    },
                )
                for verdict in decision.insufficient:
                    self._log.log(
                        "insufficient_data",
                        level="warning",
                        cdn=verdict.cdn,
                        requests=verdict.requests,
                        min_requests=self._health.min_requests,
                    )
                self._metrics.step_duration(time.monotonic() - started)
                if not decision.passed:
                    failing = ", ".join(f"{v.cdn} {v.error_ratio:.1%} 5xx" for v in decision.failing)
                    return self._rollback(host, current, etag, f"health gate failed at step {n} ({failing})")

        return self._result(host, Outcome.SUCCEEDED, current, f"{len(host.steps)} step(s) applied")

    def _rollback(self, host: HostPlan, current: Weights, etag: str, reason: str) -> HostResult:
        """One write back to the starting weights, using the ETag from our last successful write."""
        change_id = f"{self._plan.plan_id}/{host.hostname}/rollback"
        with self._log.context(step="rollback", change_id=change_id):
            self._log.log("rollback_started", level="warning", reason=reason, weights=current, target=host.start)
            try:
                record = self._client.put_record(host.hostname, host.start, change_id, etag)
            except (ApiError, StopRequested) as exc:
                if isinstance(exc, ConflictError) and exc.current:
                    current = exc.current.weights
                self._log.log("rollback_failed", level="critical", error=str(exc) or type(exc).__name__, weights=current)
                return self._result(host, Outcome.NEEDS_PERSON, current, f"{reason}; rollback failed: {exc}")
            self._log.log("rolled_back", level="warning", weights=record.weights, version=record.version)
            return self._result(host, Outcome.ROLLED_BACK, record.weights, reason)

    def _result(self, host: HostPlan, outcome: Outcome, weights: Weights, detail: str) -> HostResult:
        """Build a HostResult."""
        return HostResult(host.hostname, outcome, dict(weights), dict(host.start), detail)


# --- Summary ---


def exit_code(results: list[HostResult], interrupted: bool) -> ExitCode:
    """Highest applicable exit code."""
    codes = [EXIT_CODES[r.outcome] for r in results]
    if interrupted:
        codes.append(ExitCode.INTERRUPTED)
    return max(codes, default=ExitCode.OK)


def human_action_lines(results: list[HostResult]) -> list[str]:
    """One HUMAN ACTION REQUIRED line per hostname that needs a person."""
    return [
        f"HUMAN ACTION REQUIRED: {r.hostname}: {r.detail}. "
        f"Last known weights: {format_weights(r.weights)}. Starting weights: {format_weights(r.start)}."
        for r in results
        if r.outcome == Outcome.NEEDS_PERSON
    ]


def render_summary(plan: Plan, results: list[HostResult], code: ExitCode, dry_run: bool) -> str:
    """Final summary for stdout: outcome and last known weights per hostname."""
    width = max((len(r.hostname) for r in results), default=0)
    lines = [f"Apply plan {plan.plan_id}{' (dry run)' if dry_run else ''}", ""]
    for r in results:
        lines.append(f"{r.hostname:<{width}}  {r.outcome:<15}  {format_weights(r.weights):<34}  {r.detail}")
    lines += [""] + human_action_lines(results)

    # Totals and exit code
    counts: dict[str, int] = {}
    for r in results:
        counts[r.outcome] = counts.get(r.outcome, 0) + 1
    totals = ", ".join(f"{n} {outcome}" for outcome, n in sorted(counts.items()))
    lines.append(f"Result: {totals}; exit {int(code)}")
    return "\n".join(lines) + "\n"


# --- Helpers ---


def _same(a: Weights, b: Weights) -> bool:
    """Compare weights, treating a missing CDN as 0."""
    return all(a.get(c, 0) == b.get(c, 0) for c in set(a) | set(b))


def _require_etag(record: Record) -> str:
    """Writes need an ETag; a response without one is an API error."""
    if not record.etag:
        raise ApiError(f"no ETag returned for {record.hostname}")
    return record.etag
