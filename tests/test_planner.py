"""Tests for the planner: step algorithm, plan building, checksum, plan CLI."""

import json
import math
import random
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import MOCK_TOKEN, ROOT, MockServer

from shiftctl import cli
from shiftctl.client import Record
from shiftctl.config import Policy, load_config, load_desired
from shiftctl.exit_codes import ExitCode
from shiftctl.planner import (
    PlanError,
    build_plan,
    compute_checksum,
    compute_steps,
    load_plan,
    render_plan,
    step_problems,
    write_plan,
)

# The mock's seed records
SEED = {
    "api.streamco.example": {"alpha": 100, "bravo": 0},
    "legacy.streamco.example": {"alpha": 100},
    "search.streamco.example": {"alpha": 70, "bravo": 30},
    "status.streamco.example": {"alpha": 100, "bravo": 0},
    "video.streamco.example": {"alpha": 80, "bravo": 20},
    "web.streamco.example": {"alpha": 60, "bravo": 30, "charlie": 10},
}


def seed_records() -> list[Record]:
    """Live records as the mock starts."""
    return [Record(host, dict(w), 1, "seed", None) for host, w in SEED.items()]


def desired_policies() -> list[Policy]:
    """The provided desired/ policies."""
    config = load_config(ROOT / "shiftctl.yaml")
    return load_desired(ROOT / "desired", config).policies


def random_weights(rng: random.Random, cdns: list[str]) -> dict[str, int]:
    """Random integer weights summing to 100."""
    cuts = sorted(rng.randint(0, 100) for _ in range(len(cdns) - 1))
    return {c: b - a for c, a, b in zip(cdns, [0, *cuts], [*cuts, 100], strict=True)}


# --- Step algorithm ---


@pytest.mark.parametrize(
    "start, target, max_step, expected",
    [
        # brief example (api)
        ({"alpha": 100, "bravo": 0}, {"alpha": 50, "bravo": 50}, 25, [{"alpha": 75, "bravo": 25}, {"alpha": 50, "bravo": 50}]),
        # video
        ({"alpha": 80, "bravo": 20}, {"alpha": 20, "bravo": 80}, 30, [{"alpha": 50, "bravo": 50}, {"alpha": 20, "bravo": 80}]),
        # web: 3 CDNs, charlie drained to 0
        (
            {"alpha": 60, "bravo": 30, "charlie": 10},
            {"alpha": 50, "bravo": 50, "charlie": 0},
            10,
            [{"alpha": 55, "bravo": 40, "charlie": 5}, {"alpha": 50, "bravo": 50, "charlie": 0}],
        ),
        # status
        ({"alpha": 100, "bravo": 0}, {"alpha": 0, "bravo": 100}, 50, [{"alpha": 50, "bravo": 50}, {"alpha": 0, "bravo": 100}]),
        # README example: uneven split, the extra +1s go to charlie, bravo, then charlie (forced)
        (
            {"alpha": 60, "bravo": 30, "charlie": 10},
            {"alpha": 45, "bravo": 55, "charlie": 0},
            10,
            [
                {"alpha": 55, "bravo": 38, "charlie": 7},
                {"alpha": 50, "bravo": 47, "charlie": 3},
                {"alpha": 45, "bravo": 55, "charlie": 0},
            ],
        ),
        # one step when max_step covers the whole change
        ({"alpha": 100, "bravo": 0}, {"alpha": 60, "bravo": 40}, 50, [{"alpha": 60, "bravo": 40}]),
    ],
)
def test_expected_steps(start: dict[str, int], target: dict[str, int], max_step: int, expected: list[dict[str, int]]) -> None:
    assert compute_steps(start, target, max_step) == expected


def test_unchanged_has_no_steps() -> None:
    assert compute_steps({"alpha": 70, "bravo": 30}, {"alpha": 70, "bravo": 30}, 25) == []


def test_missing_cdn_counts_as_zero() -> None:
    # Arrange: target omits bravo, so bravo goes to 0
    steps = compute_steps({"alpha": 50, "bravo": 50}, {"alpha": 100}, 50)
    # Expect bravo drained in one step
    assert steps == [{"alpha": 100, "bravo": 0}]


def test_rounding_ties_go_to_cdn_name_order() -> None:
    # Arrange: thirds; alpha, bravo, charlie all have the same remainder in step 1
    steps = compute_steps({"alpha": 100, "bravo": 0, "charlie": 0}, {"alpha": 0, "bravo": 50, "charlie": 50}, 40)
    # Expect the extra points to go to alpha and bravo first
    assert steps[0] == {"alpha": 67, "bravo": 17, "charlie": 16}
    assert steps[-1] == {"alpha": 0, "bravo": 50, "charlie": 50}


def test_rules_hold_for_random_changes() -> None:
    # Arrange: many random 2-4 CDN changes (plain per-step rounding broke ~0.4% of these)
    rng = random.Random(7)
    for _ in range(20_000):
        cdns = ["alpha", "bravo", "charlie", "delta"][: rng.choice([2, 3, 4])]
        start, target = random_weights(rng, cdns), random_weights(rng, cdns)
        max_step = rng.randint(1, 100)
        # Act
        steps = compute_steps(start, target, max_step)
        # Expect every rule: sums, max_step, last == target, fewest steps
        assert step_problems(start, target, steps, max_step) == []
        largest = max(abs(target[c] - start[c]) for c in cdns)
        assert len(steps) == math.ceil(largest / max_step)


def test_step_problems_reports_broken_steps() -> None:
    start, target = {"alpha": 100, "bravo": 0}, {"alpha": 50, "bravo": 50}
    problems = step_problems(start, target, [{"alpha": 60, "bravo": 30}], 25)
    assert any("sums to 90" in p for p in problems)
    assert any("more than max_step" in p for p in problems)
    assert any("does not equal the target" in p for p in problems)
    assert any("expected 2" in p for p in problems)


# --- Building the plan ---


def test_plan_for_seed_data_matches_the_brief() -> None:
    # Act
    plan, issues = build_plan(desired_policies(), seed_records())
    # Expect the README table
    assert issues == [] and plan is not None
    by_host = {h.hostname: h for h in plan.hosts}
    assert by_host["api.streamco.example"].steps == [{"alpha": 75, "bravo": 25}, {"alpha": 50, "bravo": 50}]
    assert by_host["web.streamco.example"].steps[0] == {"alpha": 55, "bravo": 40, "charlie": 5}
    assert by_host["search.streamco.example"].steps == []
    assert [u.hostname for u in plan.unmanaged] == ["legacy.streamco.example"]
    # Expect version, start, target and owner recorded
    api = by_host["api.streamco.example"]
    assert (api.version, api.start, api.target, api.owner, api.max_step) == (
        1, {"alpha": 100, "bravo": 0}, {"alpha": 50, "bravo": 50}, "team-playback", 25
    )


def test_plan_does_not_add_unused_cdns() -> None:
    plan, _ = build_plan(desired_policies(), seed_records())
    assert plan is not None
    api = next(h for h in plan.hosts if h.hostname == "api.streamco.example")
    assert "charlie" not in api.start and all("charlie" not in s for s in api.steps)


def test_plan_is_deterministic() -> None:
    # Arrange: same inputs in a different order
    policies, records = desired_policies(), seed_records()
    first, _ = build_plan(policies, records)
    second, _ = build_plan(list(reversed(policies)), list(reversed(records)))
    # Expect identical plans and checksums
    assert first is not None and second is not None
    assert first == second


def test_desired_hostname_missing_live_is_an_issue() -> None:
    # Arrange: live state without video
    records = [r for r in seed_records() if r.hostname != "video.streamco.example"]
    # Expect no plan and one issue naming file and hostname
    plan, issues = build_plan(desired_policies(), records)
    assert plan is None
    assert [(i.file.name, i.hostname, i.code) for i in issues] == [
        ("playback.yaml", "video.streamco.example", "unknown_hostname")
    ]


def test_render_lists_changes_unchanged_and_unmanaged() -> None:
    plan, _ = build_plan(desired_policies(), seed_records())
    assert plan is not None
    text = render_plan(plan)
    assert f"Plan {plan.plan_id}: 4 to change, 1 unchanged, 1 unmanaged" in text
    assert "  step 1  alpha 75 / bravo 25" in text
    assert "search.streamco.example: unchanged" in text
    assert "legacy.streamco.example: unmanaged" in text


# --- Plan file & checksum ---


@pytest.fixture
def plan_file(tmp_path: Path) -> Path:
    """A valid plan.json for the seed data."""
    plan, _ = build_plan(desired_policies(), seed_records())
    assert plan is not None
    path = tmp_path / "plan.json"
    write_plan(plan, path)
    return path


def test_plan_round_trips(plan_file: Path) -> None:
    plan, _ = build_plan(desired_policies(), seed_records())
    assert load_plan(plan_file) == plan
    assert len(load_plan(plan_file).plan_id) == 12


def test_edited_plan_fails_the_checksum(plan_file: Path) -> None:
    # Arrange: change one step weight by hand
    document = json.loads(plan_file.read_text())
    document["hostnames"][0]["steps"][0] = {"alpha": 70, "bravo": 30}
    plan_file.write_text(json.dumps(document))
    # Expect a checksum error
    with pytest.raises(PlanError, match="checksum mismatch"):
        load_plan(plan_file)


def test_corrupted_plan_is_rejected(plan_file: Path) -> None:
    plan_file.write_text(plan_file.read_text()[:-40])
    with pytest.raises(PlanError, match="not valid JSON"):
        load_plan(plan_file)


def test_edit_with_recomputed_checksum_still_fails_step_rules(plan_file: Path) -> None:
    # Arrange: a step that jumps too far, with a matching checksum
    document = json.loads(plan_file.read_text())
    document["hostnames"][0]["steps"] = [{"alpha": 50, "bravo": 50}]
    del document["checksum"]
    document["checksum"] = compute_checksum(document)
    plan_file.write_text(json.dumps(document))
    # Expect the step rules to catch it
    with pytest.raises(PlanError, match="max_step"):
        load_plan(plan_file)


def test_missing_plan_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(PlanError, match="cannot read"):
        load_plan(tmp_path / "nope.json")


# --- plan CLI against the real mock ---


def run_plan_cli(server: MockServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, Path]:
    """Run `shiftctl plan` against a mock; returns (exit code, out path)."""
    config = (ROOT / "shiftctl.yaml").read_text().replace("http://127.0.0.1:8080", server.url)
    (tmp_path / "shiftctl.yaml").write_text(config)
    out = tmp_path / "plan.json"
    monkeypatch.setenv("SHIFTCTL_TOKEN", MOCK_TOKEN)
    code = cli.main(
        ["plan", "--config", str(tmp_path / "shiftctl.yaml"), "--desired", str(ROOT / "desired"), "--out", str(out)]
    )
    return code, out


def test_plan_cli_writes_a_verified_plan(
    mock_server: Callable[..., MockServer], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: real mock with some transient 503s
    server = mock_server("happy", error_rate=0.1)
    # Act
    code, out = run_plan_cli(server, tmp_path, monkeypatch)
    # Expect exit 0, a valid plan file and a readable plan on stdout
    assert code == ExitCode.OK
    plan = load_plan(out)
    assert len([h for h in plan.hosts if h.steps]) == 4
    assert "4 to change, 1 unchanged, 1 unmanaged" in capsys.readouterr().out


def test_plan_cli_list_outage_writes_no_file(
    mock_server: Callable[..., MockServer], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: pages after the first always fail
    server = mock_server("list-outage")
    # Act
    code, out = run_plan_cli(server, tmp_path, monkeypatch)
    # Expect exit 1 and no plan (never a partial one)
    assert code == ExitCode.INVALID
    assert not out.exists()
    assert "could not read live records" in capsys.readouterr().err


def test_plan_cli_without_token_writes_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("SHIFTCTL_TOKEN", raising=False)
    out = tmp_path / "plan.json"
    code = cli.main(["plan", "--config", str(ROOT / "shiftctl.yaml"), "--desired", str(ROOT / "desired"), "--out", str(out)])
    assert code == ExitCode.INVALID and not out.exists()
    assert "SHIFTCTL_TOKEN is not set" in capsys.readouterr().err
