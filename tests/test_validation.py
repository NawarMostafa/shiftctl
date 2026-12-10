"""Tests for config loading and desired-state validation."""

from collections import Counter
from pathlib import Path

import pytest

from shiftctl import cli
from shiftctl.config import Config, ConfigError, is_valid_hostname, load_config, load_desired
from shiftctl.exit_codes import ExitCode

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def config() -> Config:
    """The provided shiftctl.yaml."""
    return load_config(ROOT / "shiftctl.yaml")


def write(directory: Path, name: str, text: str) -> Path:
    """Write a test file and return its path."""
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def codes(state_issues: list) -> Counter:  # type: ignore[type-arg]
    """Count issues by (file name, hostname, code)."""
    return Counter((issue.file.name, issue.hostname, issue.code) for issue in state_issues)


# --- shiftctl.yaml ---


def test_load_provided_config(config: Config) -> None:
    assert config.api.base_url == "http://127.0.0.1:8080"
    assert config.api.token_env == "SHIFTCTL_TOKEN"
    assert config.api.timeout_seconds == 5
    assert config.cdns == ("alpha", "bravo", "charlie")
    assert config.default_max_step == 25
    assert config.health.max_error_ratio == 0.02
    assert config.health.min_requests == 500
    assert config.health.soak_seconds == 3
    assert config.concurrency == 4


def test_invalid_config_reports_every_problem(tmp_path: Path) -> None:
    # Arrange: a config where every field is wrong
    path = write(
        tmp_path,
        "shiftctl.yaml",
        """
api: {base_url: "ftp://x", token_env: "", timeout_seconds: 0}
cdns: [alpha, alpha]
defaults: {max_step: 0}
health: {max_error_ratio: 2, min_requests: -1, soak_seconds: -3}
apply: {concurrency: 0}
extra: true
""",
    )
    # Expect one issue per bad field, all in one error
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    fields = {issue.message.split()[0] for issue in excinfo.value.issues}
    assert fields == {
        "api.base_url",
        "api.token_env",
        "api.timeout_seconds",
        "cdns",
        "defaults.max_step",
        "health.max_error_ratio",
        "health.min_requests",
        "health.soak_seconds",
        "apply.concurrency",
        "unknown",
    }


def test_missing_config_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path / "nope.yaml")
    assert [i.code for i in excinfo.value.issues] == ["unreadable_file"]


def test_token_env_defaults_when_omitted(tmp_path: Path) -> None:
    text = (ROOT / "shiftctl.yaml").read_text().replace("token_env: SHIFTCTL_TOKEN", "")
    assert load_config(write(tmp_path, "c.yaml", text)).api.token_env == "SHIFTCTL_TOKEN"


# --- Provided desired state ---


def test_provided_desired_state_is_valid(config: Config) -> None:
    state = load_desired(ROOT / "desired", config)

    # Expect no issues and both files read
    assert state.issues == []
    assert [p.name for p in state.files] == ["playback.yaml", "web.yaml"]

    # Expect all five hostnames
    by_host = {p.hostname: p for p in state.policies}
    assert sorted(by_host) == [
        "api.streamco.example",
        "search.streamco.example",
        "status.streamco.example",
        "video.streamco.example",
        "web.streamco.example",
    ]

    # Expect normalized weights (missing CDN = 0), max_step and owner
    assert by_host["web.streamco.example"].weights == {"alpha": 50, "bravo": 50, "charlie": 0}
    assert by_host["web.streamco.example"].max_step == 10
    assert by_host["api.streamco.example"].max_step == 25  # default applied
    assert by_host["video.streamco.example"].max_step == 30  # own value kept
    assert by_host["api.streamco.example"].owner == "team-playback"
    assert by_host["status.streamco.example"].owner == "team-web"


def test_provided_invalid_desired_state_reports_everything_in_one_run(config: Config) -> None:
    state = load_desired(ROOT / "testdata" / "desired-invalid", config)

    # Expect exactly the 11 known problems, each with file and hostname
    assert codes(state.issues) == Counter(
        {
            ("bad.yaml", "one.streamco.example", "weights_sum"): 1,
            ("bad.yaml", "img.streamco.example", "unknown_cdn"): 1,
            ("bad.yaml", "img.streamco.example", "duplicate_hostname"): 1,
            ("bad.yaml", "Bad_Host..streamco.example", "invalid_hostname"): 1,
            ("bad.yaml", "dl.streamco.example", "weights_sum"): 1,
            ("bad.yaml", "cdn.streamco.example", "weight_out_of_range"): 2,
            ("bad.yaml", "cdn.streamco.example", "max_step_out_of_range"): 1,
            ("bad.yaml", "tv.streamco.example", "weight_not_integer"): 2,
            ("no-owner.yaml", None, "missing_owner"): 1,
        }
    )
    assert all(issue.file.name in str(issue) for issue in state.issues)


# --- Hostnames ---


@pytest.mark.parametrize(
    "hostname",
    ["a.example", "api.streamco.example", "xn--bcher-kva.example", "a-1.b2.example", "x" * 63 + ".example"],
)
def test_valid_hostnames(hostname: str) -> None:
    assert is_valid_hostname(hostname)


@pytest.mark.parametrize(
    "hostname",
    [
        "Api.streamco.example",  # uppercase
        "bad_host.example",  # underscore
        "a..example",  # empty label
        "a.example.",  # trailing dot
        "-a.example",  # leading hyphen
        "a-.example",  # trailing hyphen
        "x" * 64 + ".example",  # label longer than 63
        "localhost",  # single label
        ".".join(["a" * 63] * 4) + ".example",  # longer than 253
        "",
        123,
        None,
    ],
)
def test_invalid_hostnames(hostname: object) -> None:
    assert not is_valid_hostname(hostname)


# --- Edge cases ---


def test_booleans_and_floats_are_not_integer_weights(tmp_path: Path, config: Config) -> None:
    # Arrange: a bool weight, a float weight and a bool max_step
    write(
        tmp_path,
        "t.yaml",
        """
owner: team
policies:
  - hostname: a.example
    weights: {alpha: true, bravo: 99}
  - hostname: b.example
    weights: {alpha: 50.0, bravo: 50}
  - hostname: c.example
    weights: {alpha: 100}
    max_step: true
""",
    )
    state = load_desired(tmp_path, config)

    # Expect each rejected and no valid policies
    assert codes(state.issues) == Counter(
        {
            ("t.yaml", "a.example", "weight_not_integer"): 1,
            ("t.yaml", "b.example", "weight_not_integer"): 1,
            ("t.yaml", "c.example", "max_step_out_of_range"): 1,
        }
    )
    assert state.policies == []


def test_duplicate_hostname_across_files(tmp_path: Path, config: Config) -> None:
    # Arrange: two files with the same hostname
    policy = "  - hostname: a.example\n    weights: {alpha: 100}\n"
    write(tmp_path, "a.yaml", "owner: one\npolicies:\n" + policy)
    write(tmp_path, "b.yaml", "owner: two\npolicies:\n" + policy)
    state = load_desired(tmp_path, config)

    # Expect the second one flagged, pointing at the first file
    assert codes(state.issues) == Counter({("b.yaml", "a.example", "duplicate_hostname"): 1})
    assert "a.yaml" in state.issues[0].message


def test_duplicate_yaml_key_is_rejected(tmp_path: Path, config: Config) -> None:
    # Arrange: alpha twice in one mapping
    write(
        tmp_path,
        "t.yaml",
        "owner: team\npolicies:\n  - hostname: a.example\n    weights: {alpha: 50, alpha: 50}\n",
    )
    state = load_desired(tmp_path, config)

    # Expect a YAML error naming the key
    assert [i.code for i in state.issues] == ["invalid_yaml"]
    assert "duplicate key 'alpha'" in state.issues[0].message


def test_yaml_syntax_error_reports_line(tmp_path: Path, config: Config) -> None:
    write(tmp_path, "t.yaml", "owner: team\npolicies: [\n")
    state = load_desired(tmp_path, config)
    assert [i.code for i in state.issues] == ["invalid_yaml"]
    assert "line" in state.issues[0].message


def test_empty_and_missing_directory(tmp_path: Path, config: Config) -> None:
    assert [i.code for i in load_desired(tmp_path, config).issues] == ["no_desired_files"]
    assert [i.code for i in load_desired(tmp_path / "missing", config).issues] == ["missing_directory"]


def test_structural_problems(tmp_path: Path, config: Config) -> None:
    # Arrange: one file per structural problem
    write(tmp_path, "a_list.yaml", "- owner: team\n")
    write(tmp_path, "b_empty_owner.yaml", "owner: '  '\npolicies:\n  - hostname: b.example\n    weights: {alpha: 100}\n")
    write(tmp_path, "c_no_policies.yaml", "owner: team\npolicies: []\n")
    write(
        tmp_path,
        "d_unknown_key.yaml",
        "owner: team\nteam: x\npolicies:\n  - hostname: d.example\n    weights: {alpha: 100}\n    max_steps: 5\n",
    )
    write(
        tmp_path,
        "e_bad_weights.yaml",
        "owner: team\npolicies:\n  - hostname: e.example\n    weights: 100\n  - just-a-string\n",
    )
    state = load_desired(tmp_path, config)

    # Expect one matching issue per file
    assert codes(state.issues) == Counter(
        {
            ("a_list.yaml", None, "invalid_file"): 1,
            ("b_empty_owner.yaml", None, "missing_owner"): 1,
            ("c_no_policies.yaml", None, "invalid_policies"): 1,
            ("d_unknown_key.yaml", None, "unknown_key"): 1,
            ("d_unknown_key.yaml", "d.example", "unknown_key"): 1,
            ("e_bad_weights.yaml", "e.example", "invalid_weights"): 1,
            ("e_bad_weights.yaml", None, "invalid_policy"): 1,
        }
    )


def test_non_yaml_files_are_ignored(tmp_path: Path, config: Config) -> None:
    # Arrange: a broken non-YAML file next to a valid .yml file
    write(tmp_path, "README.md", "not yaml: [")
    write(tmp_path, "t.yml", "owner: team\npolicies:\n  - hostname: a.example\n    weights: {alpha: 100}\n")
    state = load_desired(tmp_path, config)

    # Expect only the .yml file read
    assert state.issues == []
    assert [p.hostname for p in state.policies] == ["a.example"]
    assert state.policies[0].weights == {"alpha": 100, "bravo": 0, "charlie": 0}


# --- CLI ---


def test_plan_with_invalid_desired_exits_1_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Run plan against the broken test files
    out = tmp_path / "plan.json"
    code = cli.main(
        [
            "plan",
            "--config",
            str(ROOT / "shiftctl.yaml"),
            "--desired",
            str(ROOT / "testdata" / "desired-invalid"),
            "--out",
            str(out),
        ]
    )

    # Expect exit 1, no plan file, and every error on stderr
    assert code == ExitCode.INVALID
    assert not out.exists()
    err = capsys.readouterr().err
    assert "Bad_Host..streamco.example" in err
    assert "no-owner.yaml" in err
    assert "11 validation error(s)" in err


def test_plan_with_invalid_config_exits_1(tmp_path: Path) -> None:
    # Run plan with a broken config
    bad_config = write(tmp_path, "c.yaml", "api: {}\n")
    out = tmp_path / "plan.json"
    code = cli.main(["plan", "--config", str(bad_config), "--desired", str(ROOT / "desired"), "--out", str(out)])

    # Expect exit 1 and no plan file
    assert code == ExitCode.INVALID
    assert not out.exists()
