"""End-to-end apply tests: real mock scenarios, fake-API edge cases and signals."""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import MOCK_TOKEN, ROOT, FakeApi, MockServer, Reply

from shiftctl import cli
from shiftctl.client import Record
from shiftctl.config import Policy
from shiftctl.exit_codes import ExitCode
from shiftctl.planner import build_plan, load_plan, write_plan

TARGETS = {
    "api.streamco.example": {"alpha": 50, "bravo": 50},
    "status.streamco.example": {"alpha": 0, "bravo": 100},
    "video.streamco.example": {"alpha": 20, "bravo": 80},
    "web.streamco.example": {"alpha": 50, "bravo": 50, "charlie": 0},
}

StartMock = Callable[..., MockServer]


# --- Helpers ---


def write_config(tmp_path: Path, base_url: str, soak: float = 0, concurrency: int = 4) -> Path:
    """shiftctl.yaml pointing at a test server, with a short soak."""
    text = (ROOT / "shiftctl.yaml").read_text()
    text = text.replace("http://127.0.0.1:8080", base_url)
    text = text.replace("soak_seconds: 3", f"soak_seconds: {soak}")
    text = text.replace("concurrency: 4", f"concurrency: {concurrency}")
    path = tmp_path / "shiftctl.yaml"
    path.write_text(text)
    return path


def make_plan(server: MockServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Plan the provided desired/ against the mock; returns (config, plan)."""
    monkeypatch.setenv("SHIFTCTL_TOKEN", MOCK_TOKEN)
    config, plan = write_config(tmp_path, server.url), tmp_path / "plan.json"
    assert cli.main(["plan", "--config", str(config), "--desired", str(ROOT / "desired"), "--out", str(plan)]) == 0
    return config, plan


def apply(config: Path, plan: Path, *extra: str) -> int:
    """Run `shiftctl apply`."""
    return cli.main(["apply", "--config", str(config), "--plan", str(plan), *extra])


def outcomes(stdout: str) -> dict[str, str]:
    """Hostname -> outcome from the summary table."""
    result = {}
    for line in stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(".streamco.example"):
            result[parts[0]] = parts[1]
    return result


# --- Real mock scenarios ---


def test_happy_path_reaches_every_target(
    mock_server: StartMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: transient 503s on
    server = mock_server("happy", error_rate=0.05)
    config, plan_path = make_plan(server, tmp_path, monkeypatch)
    capsys.readouterr()
    # Act
    code = apply(config, plan_path, "--metrics-file", str(tmp_path / "metrics.prom"))
    # Expect exit 0, targets reached with our change_ids, other records untouched
    assert code == ExitCode.OK
    state, plan_id = server.state(), load_plan(plan_path).plan_id
    for host, target in TARGETS.items():
        assert state[host]["weights"] == target
        assert state[host]["updated_by"] == f"{plan_id}/{host}/step-2"
    assert state["search.streamco.example"]["version"] == 1
    assert state["legacy.streamco.example"]["version"] == 1
    assert outcomes(capsys.readouterr().out)["search.streamco.example"] == "unchanged"
    assert 'shiftctl_hostname_results_total{outcome="succeeded"} 4' in (tmp_path / "metrics.prom").read_text()


def test_degraded_video_rolls_back(
    mock_server: StartMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: bravo fails for video once its weight is above 40
    server = mock_server("degraded")
    config, plan_path = make_plan(server, tmp_path, monkeypatch)
    capsys.readouterr()
    # Act
    code = apply(config, plan_path)
    # Expect video back at its start in one rollback write, the rest succeeded, exit 2
    assert code == ExitCode.PARTIAL
    result = outcomes(capsys.readouterr().out)
    assert result["video.streamco.example"] == "rolled_back"
    assert [result[h] for h in ("api.streamco.example", "status.streamco.example", "web.streamco.example")] == [
        "succeeded"
    ] * 3
    video = server.state()["video.streamco.example"]
    assert video["weights"] == {"alpha": 80, "bravo": 20}
    assert video["updated_by"].endswith("/video.streamco.example/rollback")
    assert video["version"] == 3  # step 1, then the rollback


def test_drift_is_a_conflict_and_is_not_overwritten(
    mock_server: StartMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: someone edits api in the console after planning
    server = mock_server("happy")
    config, plan_path = make_plan(server, tmp_path, monkeypatch)
    server.drift("api.streamco.example", {"alpha": 90, "bravo": 10})
    capsys.readouterr()
    # Act
    code = apply(config, plan_path)
    # Expect a conflict for api only, and the operator's change kept
    assert code == ExitCode.PARTIAL
    assert outcomes(capsys.readouterr().out)["api.streamco.example"] == "conflict"
    api = server.state()["api.streamco.example"]
    assert api["weights"] == {"alpha": 90, "bravo": 10} and api["updated_by"] == "console:operator"


def test_second_apply_reports_already_applied(
    mock_server: StartMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = mock_server("happy")
    config, plan_path = make_plan(server, tmp_path, monkeypatch)
    assert apply(config, plan_path) == ExitCode.OK
    capsys.readouterr()
    # Act: same plan again
    assert apply(config, plan_path) == ExitCode.OK
    # Expect nothing written the second time
    result = outcomes(capsys.readouterr().out)
    assert all(result[h] == "already_applied" for h in TARGETS)


def test_chaos_504s_never_cause_false_conflicts(
    mock_server: StartMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: 20% of PUTs are applied, then answered 504.
    # One worker keeps the mock's seeded randomness in a fixed order, so a 504 always happens.
    server = mock_server("chaos")
    config, plan_path = make_plan(server, tmp_path, monkeypatch)
    write_config(tmp_path, server.url, concurrency=1)
    capsys.readouterr()
    # Act
    code = apply(config, plan_path, "--metrics-file", str(tmp_path / "metrics.prom"))
    # Expect at least one ambiguous 504, and still a clean run
    captured = capsys.readouterr()
    assert 'shiftctl_api_requests_total{method="PUT",status="504"}' in (tmp_path / "metrics.prom").read_text()
    assert code == ExitCode.OK, captured.out
    assert "conflict" not in outcomes(captured.out).values()
    for host, target in TARGETS.items():
        assert server.state()[host]["weights"] == target


def test_dry_run_reads_only(
    mock_server: StartMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: one record drifted since planning
    server = mock_server("happy")
    config, plan_path = make_plan(server, tmp_path, monkeypatch)
    server.drift("web.streamco.example", {"alpha": 60, "bravo": 40})
    before = server.state()
    capsys.readouterr()
    # Act
    code = apply(config, plan_path, "--dry-run")
    # Expect no writes, a conflict for web and would_apply for the others
    assert server.state() == before
    result = outcomes(capsys.readouterr().out)
    assert result["web.streamco.example"] == "conflict"
    assert result["api.streamco.example"] == "would_apply"
    assert code == ExitCode.PARTIAL


def test_tampered_plan_is_refused_before_any_write(
    mock_server: StartMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: edit a step in plan.json
    server = mock_server("happy")
    config, plan_path = make_plan(server, tmp_path, monkeypatch)
    document = json.loads(plan_path.read_text())
    document["hostnames"][0]["steps"][0] = {"alpha": 60, "bravo": 40}
    plan_path.write_text(json.dumps(document))
    # Act / Expect exit 1, nothing changed
    assert apply(config, plan_path) == ExitCode.INVALID
    assert "checksum mismatch" in capsys.readouterr().err
    assert all(r["version"] == 1 for r in server.state().values())


def test_bad_token_fails_the_precheck(
    mock_server: StartMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = mock_server("happy")
    config, plan_path = make_plan(server, tmp_path, monkeypatch)
    monkeypatch.setenv("SHIFTCTL_TOKEN", "wrong")
    assert apply(config, plan_path) == ExitCode.INVALID
    assert "rejected the token" in capsys.readouterr().err
    assert all(r["version"] == 1 for r in server.state().values())


# --- Fake API: cases the mock cannot produce ---

HOST = "api.streamco.example"
RECORD = f"/v1/records/{HOST}"
HEALTH = f"/v1/health/{HOST}"


def record_reply(weights: dict[str, int], version: int, updated_by: str = "seed") -> Reply:
    """A 200 record reply with ETag."""
    body = {"hostname": HOST, "weights": weights, "version": version, "updated_by": updated_by}
    return 200, body, {"ETag": f'"{version}"'}


def health_reply(bravo_errors: int) -> Reply:
    """Health with 250k requests per CDN."""
    cdns = {"alpha": {"requests": 250_000, "errors_5xx": 0}, "bravo": {"requests": 250_000, "errors_5xx": bravo_errors}}
    return 200, {"hostname": HOST, "window_seconds": 60, "cdns": cdns}, {}


def fake_setup(fake_api: FakeApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """One-step plan for api (100/0 -> 50/50) against the fake; returns (config, plan)."""
    policy = Policy(HOST, "team", Path("p.yaml"), {"alpha": 50, "bravo": 50}, 50)
    plan, _ = build_plan([policy], [Record(HOST, {"alpha": 100, "bravo": 0}, 1, "seed", None)])
    assert plan is not None
    plan_path = tmp_path / "plan.json"
    write_plan(plan, plan_path)
    monkeypatch.setenv("SHIFTCTL_TOKEN", "t")
    return write_config(tmp_path, fake_api.url, concurrency=1), plan_path


def test_failed_rollback_needs_a_person(
    fake_api: FakeApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: step lands, health fails, the rollback write gets 412
    config, plan_path = fake_setup(fake_api, tmp_path, monkeypatch)
    fake_api.script("GET", RECORD, record_reply({"alpha": 100, "bravo": 0}, 1))
    fake_api.script("GET", HEALTH, health_reply(bravo_errors=20_000))
    current = {"hostname": HOST, "weights": {"alpha": 30, "bravo": 70}, "version": 3, "updated_by": "console:operator"}
    fake_api.script(
        "PUT", RECORD, record_reply({"alpha": 50, "bravo": 50}, 2, "x"), (412, {"current": current}, {"ETag": '"3"'})
    )
    # Act
    code = apply(config, plan_path)
    # Expect exit 3 and a clear human-action line with last known and starting weights
    captured = capsys.readouterr()
    assert code == ExitCode.NEEDS_PERSON
    line = next(text for text in captured.out.splitlines() if text.startswith("HUMAN ACTION REQUIRED"))
    assert HOST in line
    assert "Last known weights: alpha 30 / bravo 70" in line
    assert "Starting weights: alpha 100 / bravo 0" in line
    assert "HUMAN ACTION REQUIRED" in captured.err
    assert len(fake_api.calls("PUT", RECORD)) == 2  # one step, one rollback, no retry of the 412


def test_record_vanished_needs_a_person(
    fake_api: FakeApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, plan_path = fake_setup(fake_api, tmp_path, monkeypatch)  # no GET route scripted -> 404
    assert apply(config, plan_path) == ExitCode.NEEDS_PERSON
    assert fake_api.calls("PUT", RECORD) == []


def test_412_on_a_step_stops_without_rollback(
    fake_api: FakeApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: version matches on read, but someone writes before our PUT
    config, plan_path = fake_setup(fake_api, tmp_path, monkeypatch)
    fake_api.script("GET", RECORD, record_reply({"alpha": 100, "bravo": 0}, 1))
    current = {"hostname": HOST, "weights": {"alpha": 90, "bravo": 10}, "version": 2}
    fake_api.script("PUT", RECORD, (412, {"current": current}, {}))
    # Expect a conflict, exit 2, exactly one PUT
    assert apply(config, plan_path) == ExitCode.PARTIAL
    assert outcomes(capsys.readouterr().out)[HOST] == "conflict"
    assert len(fake_api.calls("PUT", RECORD)) == 1


def test_missing_health_data_rolls_back(
    fake_api: FakeApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: health endpoint unavailable (404, not retried)
    config, plan_path = fake_setup(fake_api, tmp_path, monkeypatch)
    fake_api.script("GET", RECORD, record_reply({"alpha": 100, "bravo": 0}, 1))
    fake_api.script("PUT", RECORD, record_reply({"alpha": 50, "bravo": 50}, 2), record_reply({"alpha": 100, "bravo": 0}, 3))
    # Expect a rollback to the start using the ETag of our step write
    assert apply(config, plan_path) == ExitCode.PARTIAL
    assert outcomes(capsys.readouterr().out)[HOST] == "rolled_back"
    rollback = fake_api.calls("PUT", RECORD)[1]
    assert rollback.headers["If-Match"] == '"2"'
    assert rollback.body["weights"] == {"alpha": 100, "bravo": 0}
    assert rollback.body["change_id"].endswith(f"/{HOST}/rollback")


# --- Signals ---


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_signal_stops_quickly_with_last_known_weights(
    sig: signal.Signals, mock_server: StartMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange: a 30 s soak, so the run would take minutes
    server = mock_server("happy")
    config, plan_path = make_plan(server, tmp_path, monkeypatch)
    write_config(tmp_path, server.url, soak=30)
    process = subprocess.Popen(
        [sys.executable, "-m", "shiftctl", "apply", "--config", str(config), "--plan", str(plan_path)],
        cwd=ROOT,
        env={**os.environ, "SHIFTCTL_TOKEN": MOCK_TOKEN},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    # Wait for the first step write, then signal
    assert process.stderr is not None
    for line in process.stderr:
        if '"event": "step_written"' in line:
            break
    started = time.monotonic()
    process.send_signal(sig)
    stdout, _ = process.communicate(timeout=20)
    # Expect exit 130 within a few seconds, and last known weights printed
    assert process.returncode == ExitCode.INTERRUPTED
    assert time.monotonic() - started < 8
    result = outcomes(stdout)
    assert "interrupted" in result.values()
    assert "Result:" in stdout and "alpha" in stdout
    # No step after the signal: nobody reached step 2
    assert not any(r["updated_by"].endswith("step-2") for r in server.state().values())
