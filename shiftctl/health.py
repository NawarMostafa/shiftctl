"""Health gate: a pure function deciding whether a step's CDNs are healthy."""

from dataclasses import dataclass
from typing import Literal

from shiftctl.client import CdnStats

Status = Literal["ok", "fail", "insufficient_data", "no_traffic"]


@dataclass(frozen=True)
class CdnVerdict:
    """Gate result for one CDN."""

    cdn: str
    weight: int
    requests: int
    errors_5xx: int
    status: Status

    @property
    def error_ratio(self) -> float:
        """5xx share of requests (0 when there were none)."""
        return self.errors_5xx / self.requests if self.requests else 0.0


@dataclass(frozen=True)
class HealthDecision:
    """Gate result for one step."""

    verdicts: list[CdnVerdict]

    @property
    def passed(self) -> bool:
        """True unless a CDN failed."""
        return not self.failing

    @property
    def failing(self) -> list[CdnVerdict]:
        """CDNs that failed the gate."""
        return [v for v in self.verdicts if v.status == "fail"]

    @property
    def insufficient(self) -> list[CdnVerdict]:
        """CDNs with traffic but too few requests to judge (pass with a warning)."""
        return [v for v in self.verdicts if v.status == "insufficient_data"]


def evaluate_health(
    weights: dict[str, int], stats: dict[str, CdnStats], max_error_ratio: float, min_requests: int
) -> HealthDecision:
    """Fail a CDN only if weight > 0, requests >= min_requests and error ratio > max_error_ratio."""
    verdicts = []
    for cdn in sorted(weights):
        sample = stats.get(cdn, CdnStats(requests=0, errors_5xx=0))  # no data = 0 requests
        weight = weights[cdn]
        # Pick the status for this CDN
        status: Status
        if weight <= 0:
            status = "no_traffic"
        elif sample.requests < min_requests:
            status = "insufficient_data"  # too small to judge: pass, but warn
        elif sample.errors_5xx / sample.requests > max_error_ratio:
            status = "fail"
        else:
            status = "ok"
        verdicts.append(CdnVerdict(cdn, weight, sample.requests, sample.errors_5xx, status))
    return HealthDecision(verdicts)
