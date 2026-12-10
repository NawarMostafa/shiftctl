"""Structured JSON logs on stderr and Prometheus metrics for a run."""

import json
import os
import sys
import tempfile
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

STEP_BUCKETS = (0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)  # seconds


# --- Logs ---


class JsonLogger:
    """One JSON object per line; fields from log_context() are added automatically."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream
        self._lock = threading.RLock()  # re-entrant: a signal handler may log while main holds it
        self._local = threading.local()

    def log(self, event: str, level: str = "info", **fields: Any) -> None:
        """Write one log line."""
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": level,
            "event": event,
            **getattr(self._local, "context", {}),
            **fields,
        }
        line = json.dumps(record, sort_keys=False, default=str)
        with self._lock:  # keep lines from different threads whole
            stream = self._stream or sys.stderr
            print(line, file=stream, flush=True)

    @contextmanager
    def context(self, **fields: Any) -> Iterator[None]:
        """Add fields (e.g. hostname, step, change_id) to every log line in this thread."""
        previous = getattr(self._local, "context", {})
        self._local.context = {**previous, **fields}
        try:
            yield
        finally:
            self._local.context = previous


# --- Metrics ---


class Metrics:
    """Thread-safe counters and a step-duration histogram."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests: Counter[tuple[str, str]] = Counter()
        self.retries: Counter[str] = Counter()
        self.results: Counter[str] = Counter()
        self.step_durations: list[float] = []

    def api_request(self, method: str, status: str) -> None:
        """Count one API request."""
        with self._lock:
            self.requests[(method, status)] += 1

    def retry(self, reason: str) -> None:
        """Count one retry."""
        with self._lock:
            self.retries[reason] += 1

    def step_duration(self, seconds: float) -> None:
        """Record one step (write, soak and health check)."""
        with self._lock:
            self.step_durations.append(seconds)

    def hostname_result(self, outcome: str) -> None:
        """Count one hostname outcome."""
        with self._lock:
            self.results[outcome] += 1

    def render(self) -> str:
        """Prometheus text exposition format."""
        with self._lock:
            lines: list[str] = []
            # API requests by method and status
            lines += _header("shiftctl_api_requests_total", "counter", "API requests by method and status.")
            for (method, status), count in sorted(self.requests.items()):
                lines.append(f'shiftctl_api_requests_total{{method="{method}",status="{status}"}} {count}')
            # Retries by reason
            lines += _header("shiftctl_retries_total", "counter", "Retried API requests by reason.")
            for reason, count in sorted(self.retries.items()):
                lines.append(f'shiftctl_retries_total{{reason="{reason}"}} {count}')
            # Step duration histogram (cumulative buckets)
            lines += _header(
                "shiftctl_step_duration_seconds", "histogram", "Duration of one step: write, soak and health check."
            )
            for bound in STEP_BUCKETS:
                count = sum(1 for d in self.step_durations if d <= bound)
                lines.append(f'shiftctl_step_duration_seconds_bucket{{le="{bound}"}} {count}')
            lines.append(f'shiftctl_step_duration_seconds_bucket{{le="+Inf"}} {len(self.step_durations)}')
            lines.append(f"shiftctl_step_duration_seconds_sum {sum(self.step_durations):.3f}")
            lines.append(f"shiftctl_step_duration_seconds_count {len(self.step_durations)}")
            # Hostname results by outcome
            lines += _header("shiftctl_hostname_results_total", "counter", "Hostnames by final outcome.")
            for outcome, count in sorted(self.results.items()):
                lines.append(f'shiftctl_hostname_results_total{{outcome="{outcome}"}} {count}')
            return "\n".join(lines) + "\n"

    def write(self, path: Path) -> None:
        """Write the metrics file atomically."""
        directory = path.parent if str(path.parent) else Path(".")
        with tempfile.NamedTemporaryFile("w", dir=directory, prefix=f".{path.name}.", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            tmp_path.write_text(self.render(), encoding="utf-8")
            os.replace(tmp_path, path)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise


def _header(name: str, kind: str, help_text: str) -> list[str]:
    """HELP and TYPE lines for one metric."""
    return [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
