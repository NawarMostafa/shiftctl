"""Tests for CLI argument parsing and exit-code wiring."""

import pytest

from shiftctl import cli
from shiftctl.exit_codes import ExitCode, highest

# --- Exit codes ---


def test_highest_exit_code_wins() -> None:
    assert highest([ExitCode.OK, ExitCode.PARTIAL, ExitCode.NEEDS_PERSON]) == ExitCode.NEEDS_PERSON
    assert highest([ExitCode.PARTIAL, ExitCode.INTERRUPTED]) == ExitCode.INTERRUPTED
    assert highest([]) == ExitCode.OK


# --- Argument parsing ---


def test_plan_requires_config_desired_and_out() -> None:
    args = cli.build_parser().parse_args(
        ["plan", "--config", "shiftctl.yaml", "--desired", "desired", "--out", "plan.json"]
    )
    assert args.command == "plan"
    assert str(args.out) == "plan.json"
    assert args.handler is cli.run_plan


def test_apply_flags_default_off() -> None:
    args = cli.build_parser().parse_args(["apply", "--config", "c.yaml", "--plan", "plan.json"])
    assert args.dry_run is False
    assert args.metrics_file is None
    assert args.handler is cli.run_apply


def test_apply_dry_run_and_metrics_file() -> None:
    args = cli.build_parser().parse_args(
        ["apply", "--config", "c.yaml", "--plan", "p.json", "--dry-run", "--metrics-file", "m.prom"]
    )
    assert args.dry_run is True
    assert str(args.metrics_file) == "m.prom"


@pytest.mark.parametrize(
    "argv",
    [
        [],  # no subcommand
        ["plan", "--config", "c.yaml"],  # missing --desired / --out
        ["apply", "--plan", "p.json"],  # missing --config
        ["bogus"],  # unknown subcommand
        ["apply", "--config", "c.yaml", "--plan", "p.json", "--token", "secret"],  # token flag must not exist
    ],
)
def test_usage_errors_exit_invalid_not_two(argv: list[str]) -> None:
    # argparse's 2 would mean "partial run"
    assert cli.main(argv) == ExitCode.INVALID


def test_help_exits_zero() -> None:
    assert cli.main(["--help"]) == ExitCode.OK


def test_no_token_flag_exists() -> None:
    parser = cli.build_parser()
    for action in parser._subparsers._group_actions[0].choices["apply"]._actions:  # type: ignore[union-attr]
        assert not any("token" in opt for opt in action.option_strings)
