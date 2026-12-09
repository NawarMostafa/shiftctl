"""Process exit codes; when several apply, the highest wins."""

from collections.abc import Iterable
from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0  # all succeeded, unchanged or already applied
    INVALID = 1  # bad input or failed pre-check, no writes
    PARTIAL = 2  # a rollback or conflict happened
    NEEDS_PERSON = 3  # e.g. a failed rollback
    INTERRUPTED = 130  # SIGINT / SIGTERM


def highest(codes: Iterable[ExitCode]) -> ExitCode:
    """Highest code wins."""
    return max(codes, default=ExitCode.OK)
