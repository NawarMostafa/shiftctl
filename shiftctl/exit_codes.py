"""Process exit codes (BRIEF "Exit codes"). When several apply, the highest wins."""

from collections.abc import Iterable
from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    """Every hostname succeeded, was unchanged, or was already applied."""

    INVALID = 1
    """Input was invalid or a pre-check failed. The tool made no writes."""

    PARTIAL = 2
    """The run finished, but at least one hostname rolled back or was skipped as a conflict."""

    NEEDS_PERSON = 3
    """At least one hostname needs a person, for example after a failed rollback."""

    INTERRUPTED = 130
    """A signal interrupted the run."""


def highest(codes: Iterable[ExitCode]) -> ExitCode:
    """Combine several exit codes into one: the highest applicable code wins."""
    return max(codes, default=ExitCode.OK)
