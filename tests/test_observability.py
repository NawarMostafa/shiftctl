"""Tests for JSON logs and Prometheus metrics."""

import io
import json
from pathlib import Path

from shiftctl.observability import JsonLogger, Metrics


def test_log_lines_are_json_with_context() -> None:
    # Arrange
    stream = io.StringIO()
    logger = JsonLogger(stream)
    # Act: one line inside a context, one outside
    with logger.context(hostname="api.streamco.example", step=1, change_id="p/api/step-1"):
        logger.log("step_written", weights={"alpha": 75})
    logger.log("apply_finished", exit_code=0)
    # Expect context fields only on the first line
    first, second = (json.loads(line) for line in stream.getvalue().splitlines())
    assert first["event"] == "step_written" and first["change_id"] == "p/api/step-1" and first["step"] == 1
    assert first["level"] == "info" and "ts" in first
    assert "hostname" not in second


def test_metrics_render_prometheus_text(tmp_path: Path) -> None:
    # Arrange
    metrics = Metrics()
    metrics.api_request("GET", "200")
    metrics.api_request("GET", "200")
    metrics.api_request("PUT", "504")
    metrics.retry("server_error")
    metrics.step_duration(0.7)
    metrics.step_duration(3.0)
    metrics.hostname_result("succeeded")
    # Act
    path = tmp_path / "metrics.prom"
    metrics.write(path)
    text = path.read_text()
    # Expect every metric, with HELP/TYPE and cumulative buckets
    assert 'shiftctl_api_requests_total{method="GET",status="200"} 2' in text
    assert 'shiftctl_api_requests_total{method="PUT",status="504"} 1' in text
    assert 'shiftctl_retries_total{reason="server_error"} 1' in text
    assert "# TYPE shiftctl_step_duration_seconds histogram" in text
    assert 'shiftctl_step_duration_seconds_bucket{le="1.0"} 1' in text
    assert 'shiftctl_step_duration_seconds_bucket{le="5.0"} 2' in text
    assert 'shiftctl_step_duration_seconds_bucket{le="+Inf"} 2' in text
    assert "shiftctl_step_duration_seconds_count 2" in text
    assert 'shiftctl_hostname_results_total{outcome="succeeded"} 1' in text
