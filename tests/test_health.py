"""Tests for the pure health gate."""

import pytest

from shiftctl.client import CdnStats
from shiftctl.health import evaluate_health

MAX_RATIO = 0.02
MIN_REQUESTS = 500


def status_of(weight: int, requests: int, errors: int) -> str:
    """Gate status for a single CDN."""
    decision = evaluate_health({"bravo": weight}, {"bravo": CdnStats(requests, errors)}, MAX_RATIO, MIN_REQUESTS)
    return decision.verdicts[0].status


@pytest.mark.parametrize(
    "weight, requests, errors, expected",
    [
        (50, 250_000, 20_000, "fail"),  # 8% errors (degraded video)
        (50, 1_000, 21, "fail"),  # just above 2%
        (50, 1_000, 20, "ok"),  # exactly 2% is not above the limit
        (50, 250_000, 250, "ok"),  # 0.1% baseline
        (50, 500, 100, "fail"),  # exactly min_requests counts as enough data
        (50, 499, 499, "insufficient_data"),  # below min_requests: pass with a warning
        (50, 20, 1, "insufficient_data"),  # status host: ~40 rpm
        (0, 250_000, 250_000, "no_traffic"),  # weight 0 never fails
    ],
)
def test_cdn_status(weight: int, requests: int, errors: int, expected: str) -> None:
    assert status_of(weight, requests, errors) == expected


def test_one_failing_cdn_fails_the_step() -> None:
    # Arrange: alpha healthy, bravo at 8%
    stats = {"alpha": CdnStats(250_000, 250), "bravo": CdnStats(250_000, 20_000)}
    # Act
    decision = evaluate_health({"alpha": 50, "bravo": 50}, stats, MAX_RATIO, MIN_REQUESTS)
    # Expect a failed gate naming bravo only
    assert not decision.passed
    assert [v.cdn for v in decision.failing] == ["bravo"]
    assert decision.failing[0].error_ratio == pytest.approx(0.08)


def test_insufficient_data_passes_with_a_warning() -> None:
    stats = {"alpha": CdnStats(20, 1), "bravo": CdnStats(20, 1)}
    decision = evaluate_health({"alpha": 50, "bravo": 50}, stats, MAX_RATIO, MIN_REQUESTS)
    assert decision.passed
    assert [v.cdn for v in decision.insufficient] == ["alpha", "bravo"]


def test_missing_stats_count_as_no_requests() -> None:
    decision = evaluate_health({"alpha": 100}, {}, MAX_RATIO, MIN_REQUESTS)
    assert decision.passed and decision.verdicts[0].status == "insufficient_data"
