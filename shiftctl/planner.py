"""Turn desired policies and live records into a deterministic, checksummed plan."""

import hashlib
import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from shiftctl.client import Record
from shiftctl.config import Issue, Policy

PLAN_FORMAT = 1
Weights = dict[str, int]


# --- Data types ---


class PlanError(Exception):
    """plan.json is unreadable, edited, corrupted or inconsistent."""


@dataclass(frozen=True)
class HostPlan:
    """Steps for one managed hostname; no steps means unchanged."""

    hostname: str
    owner: str
    source: str
    max_step: int
    version: int  # live version the plan started from
    start: Weights
    target: Weights
    steps: list[Weights]


@dataclass(frozen=True)
class UnmanagedHost:
    """A live record with no desired policy; never changed."""

    hostname: str
    version: int
    weights: Weights


@dataclass(frozen=True)
class Plan:
    """A complete plan with its checksum."""

    hosts: list[HostPlan]
    unmanaged: list[UnmanagedHost]
    checksum: str

    @property
    def plan_id(self) -> str:
        """Short id used in change_id values."""
        return self.checksum[:12]


# --- Step algorithm ---


def compute_steps(start: Weights, target: Weights, max_step: int) -> list[Weights]:
    """Fewest integer steps from start to target, none moving a CDN more than max_step."""
    # Align both sides on the same CDNs (missing = 0)
    cdns = sorted(set(start) | set(target))
    begin = {c: start.get(c, 0) for c in cdns}
    end = {c: target.get(c, 0) for c in cdns}

    # Fewest steps = ceil(largest change / max_step)
    largest = max(abs(end[c] - begin[c]) for c in cdns)
    if largest == 0:
        return []
    count = math.ceil(largest / max_step)

    # Each CDN moves floor(delta / count) per step, plus 1 in `extra` of the steps.
    # Both sizes are <= max_step, so rounding can never break the max_step rule.
    base = {c: (end[c] - begin[c]) // count for c in cdns}
    extra = {c: (end[c] - begin[c]) - base[c] * count for c in cdns}  # 0 .. count-1
    per_step = -sum(base.values())  # +1s needed in every step to keep the sum at 100

    current = dict(begin)
    steps: list[Weights] = []
    for i in range(1, count + 1):
        steps_left = count - i + 1
        # First, CDNs whose remaining +1s need every remaining step
        must = [c for c in cdns if extra[c] == steps_left]

        # Then the CDNs furthest behind the straight line (largest remainder); ties by name
        def behind(c: str) -> Fraction:
            return begin[c] + Fraction(end[c] - begin[c]) * i / count - (current[c] + base[c])

        others = sorted((c for c in cdns if 0 < extra[c] < steps_left), key=lambda c: (-behind(c), c))
        chosen = set(must + others[: per_step - len(must)])

        # Move every CDN and record the step
        for c in cdns:
            current[c] += base[c] + (1 if c in chosen else 0)
            extra[c] -= 1 if c in chosen else 0
        steps.append(dict(current))

    # Guard the invariants; a failure here is a bug, never a bad input
    problems = step_problems(begin, end, steps, max_step)
    if problems:
        raise AssertionError(f"step algorithm broke its invariants: {problems}")
    return steps


def step_problems(start: Weights, target: Weights, steps: list[Weights], max_step: int) -> list[str]:
    """Check the step rules; returns readable problems (empty = valid)."""
    problems: list[str] = []
    cdns = sorted(set(start) | set(target))

    # Each step: integers 0-100 summing to 100
    for n, step in enumerate(steps, start=1):
        values = list(step.values())
        if any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 100 for v in values):
            problems.append(f"step {n} has a weight that is not an integer 0-100")
        elif sum(values) != 100:
            problems.append(f"step {n} sums to {sum(values)}, not 100")

    # No CDN moves more than max_step between consecutive states
    previous = start
    for n, step in enumerate(steps, start=1):
        for cdn in sorted(set(cdns) | set(step)):
            if abs(step.get(cdn, 0) - previous.get(cdn, 0)) > max_step:
                problems.append(f"step {n} moves {cdn} by more than max_step {max_step}")
        previous = step

    # Ends at the target, with the fewest steps
    largest = max((abs(target.get(c, 0) - start.get(c, 0)) for c in cdns), default=0)
    if not _same(previous, target):
        problems.append("last step does not equal the target")
    if len(steps) != math.ceil(largest / max_step):
        problems.append(f"{len(steps)} steps, expected {math.ceil(largest / max_step)}")
    return problems


def _same(a: Weights, b: Weights) -> bool:
    """Compare weights, treating a missing CDN as 0."""
    return all(a.get(c, 0) == b.get(c, 0) for c in set(a) | set(b))


# --- Building the plan ---


def build_plan(policies: list[Policy], records: list[Record]) -> tuple[Plan | None, list[Issue]]:
    """Match policies to live records and compute steps; issues mean no plan."""
    live = {r.hostname: r for r in records}

    # Every desired hostname must exist live, with sane weights
    issues: list[Issue] = []
    for policy in policies:
        record = live.get(policy.hostname)
        if record is None:
            issues.append(Issue(policy.source, policy.hostname, "unknown_hostname", "not found in live records"))
        elif sum(record.weights.values()) != 100:
            issues.append(
                Issue(policy.source, policy.hostname, "invalid_live_weights", "live weights do not sum to 100")
            )
    if issues:
        return None, issues

    # One HostPlan per policy, sorted by hostname for determinism
    hosts = []
    for policy in sorted(policies, key=lambda p: p.hostname):
        record = live[policy.hostname]
        # Keep the record's CDNs plus any the target turns on (don't add unused zeros)
        cdns = sorted(set(record.weights) | {c for c, w in policy.weights.items() if w > 0})
        start = {c: record.weights.get(c, 0) for c in cdns}
        target = {c: policy.weights.get(c, 0) for c in cdns}
        hosts.append(
            HostPlan(
                hostname=policy.hostname,
                owner=policy.owner,
                source=policy.source.name,  # file name only, so the path used doesn't change the checksum
                max_step=policy.max_step,
                version=record.version,
                start=start,
                target=target,
                steps=compute_steps(start, target, policy.max_step),
            )
        )

    # Live records without a policy are reported, never changed
    managed = {p.hostname for p in policies}
    unmanaged = [
        UnmanagedHost(r.hostname, r.version, dict(r.weights))
        for r in sorted(records, key=lambda r: r.hostname)
        if r.hostname not in managed
    ]
    return Plan(hosts, unmanaged, compute_checksum(_body(hosts, unmanaged))), []


# --- Plan file ---


def _body(hosts: list[HostPlan], unmanaged: list[UnmanagedHost]) -> dict[str, Any]:
    """The plan content covered by the checksum."""
    return {
        "format": PLAN_FORMAT,
        "hostnames": [asdict(h) for h in hosts],
        "unmanaged": [asdict(u) for u in unmanaged],
    }


def compute_checksum(body: dict[str, Any]) -> str:
    """SHA-256 over canonical JSON (integrity only, not authenticity)."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def write_plan(plan: Plan, path: Path) -> None:
    """Write plan.json atomically, so a crash never leaves a partial file."""
    document = _body(plan.hosts, plan.unmanaged) | {"checksum": plan.checksum}
    text = json.dumps(document, indent=2, sort_keys=True) + "\n"
    # Write a temp file next to the target, then rename over it
    directory = path.parent if str(path.parent) else Path(".")
    with tempfile.NamedTemporaryFile("w", dir=directory, prefix=f".{path.name}.", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError:
        tmp_path.unlink(missing_ok=True)  # never leave a half-written temp file
        raise


def load_plan(path: Path) -> Plan:
    """Read plan.json, verify its checksum and step rules; raise PlanError on any problem."""
    # Read and parse
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PlanError(f"cannot read {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise PlanError(f"{path} is not valid JSON") from exc
    if not isinstance(document, dict) or not isinstance(document.get("checksum"), str):
        raise PlanError(f"{path} has no checksum")

    # Verify the checksum before trusting anything else
    body = {k: v for k, v in document.items() if k != "checksum"}
    if compute_checksum(body) != document["checksum"]:
        raise PlanError(f"{path} checksum mismatch: the plan was edited or corrupted")
    if body.get("format") != PLAN_FORMAT:
        raise PlanError(f"{path} has unsupported format {body.get('format')!r}")

    # Rebuild typed objects
    try:
        hosts = [HostPlan(**h) for h in body["hostnames"]]
        unmanaged = [UnmanagedHost(**u) for u in body["unmanaged"]]
    except (KeyError, TypeError) as exc:
        raise PlanError(f"{path} is malformed: {exc}") from exc

    # Re-check the step rules (a checksum can be recomputed by hand)
    for host in hosts:
        problems = step_problems(host.start, host.target, host.steps, host.max_step)
        if problems:
            raise PlanError(f"{path}: {host.hostname}: {'; '.join(problems)}")
    return Plan(hosts, unmanaged, document["checksum"])


# --- Readable output ---


def format_weights(weights: Weights) -> str:
    """e.g. 'alpha 75 / bravo 25'."""
    return " / ".join(f"{cdn} {weights[cdn]}" for cdn in sorted(weights))


def render_plan(plan: Plan) -> str:
    """Human-readable plan for stdout."""
    changes = [h for h in plan.hosts if h.steps]
    unchanged = [h for h in plan.hosts if not h.steps]
    lines = [
        f"Plan {plan.plan_id}: {len(changes)} to change, {len(unchanged)} unchanged, "
        f"{len(plan.unmanaged)} unmanaged",
        "",
    ]

    # Hostnames that change, with every step
    for host in changes:
        lines.append(f"{host.hostname}  ({host.owner}, {host.source}, version {host.version}, max_step {host.max_step})")
        lines.append(f"  start   {format_weights(host.start)}")
        for n, step in enumerate(host.steps, start=1):
            lines.append(f"  step {n}  {format_weights(step)}")
        lines.append("")

    # Hostnames left alone
    for host in unchanged:
        lines.append(f"{host.hostname}: unchanged ({format_weights(host.start)})")
    for item in plan.unmanaged:
        lines.append(f"{item.hostname}: unmanaged, never changed ({format_weights(item.weights)})")
    return "\n".join(lines).rstrip() + "\n"
