"""Load and strictly validate shiftctl.yaml and the desired-state files."""

import re
from collections.abc import Hashable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

DEFAULT_TOKEN_ENV = "SHIFTCTL_TOKEN"

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"  # one DNS label, no edge hyphens
_HOSTNAME_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})+$")  # 2+ labels, no trailing dot
_MAX_HOSTNAME_LENGTH = 253

_FILE_KEYS = frozenset({"owner", "policies"})
_POLICY_KEYS = frozenset({"hostname", "weights", "max_step"})


# --- Data types ---


@dataclass(frozen=True)
class Issue:
    """One validation problem; `code` is stable for tests."""

    file: Path
    hostname: str | None
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.file}: {self.hostname or '-'}: {self.message}"


class ConfigError(Exception):
    """shiftctl.yaml is unreadable or invalid; carries every issue."""

    def __init__(self, issues: list[Issue]) -> None:
        super().__init__(f"{len(issues)} configuration error(s)")
        self.issues = issues


@dataclass(frozen=True)
class ApiConfig:
    """api section of shiftctl.yaml."""

    base_url: str
    token_env: str
    timeout_seconds: float


@dataclass(frozen=True)
class HealthConfig:
    """health section of shiftctl.yaml."""

    max_error_ratio: float
    min_requests: int
    soak_seconds: float


@dataclass(frozen=True)
class Config:
    """Validated shiftctl.yaml."""

    api: ApiConfig
    cdns: tuple[str, ...]
    default_max_step: int
    health: HealthConfig
    concurrency: int


@dataclass(frozen=True)
class Policy:
    """Validated policy: weights cover every CDN (missing = 0), max_step has the default applied."""

    hostname: str
    owner: str
    source: Path
    weights: dict[str, int]
    max_step: int


@dataclass
class DesiredState:
    """Result of loading desired/: files read, valid policies, all issues."""

    files: list[Path] = field(default_factory=list)
    policies: list[Policy] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)


# --- YAML loading ---


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys."""


def _construct_mapping_no_duplicates(loader: _StrictLoader, node: yaml.MappingNode, deep: bool = False) -> Any:
    """Build a mapping, failing on a repeated key."""
    loader.flatten_mapping(node)

    # Reject keys seen twice in the same mapping
    seen: set[Hashable] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if isinstance(key, Hashable):
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"duplicate key {key!r}",
                    key_node.start_mark,
                )
            seen.add(key)

    # Build the mapping the normal way
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


# Use the duplicate-key check for every mapping
_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping_no_duplicates)


def _load_yaml(path: Path) -> tuple[Any, Issue | None]:
    """Parse one YAML file; returns (data, None) or (None, issue)."""
    # Read the file
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, Issue(path, None, "unreadable_file", f"cannot read file: {exc.strerror or exc}")

    # Parse it as YAML
    try:
        return yaml.load(text, Loader=_StrictLoader), None  # noqa: S506 - _StrictLoader is a SafeLoader
    except yaml.YAMLError as exc:
        return None, Issue(path, None, "invalid_yaml", f"invalid YAML: {_describe_yaml_error(exc)}")


def _describe_yaml_error(exc: yaml.YAMLError) -> str:
    """Short YAML error with line and column."""
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
        mark = exc.problem_mark
        return f"{exc.problem} (line {mark.line + 1}, column {mark.column + 1})"
    return str(exc)


# --- Value checks ---


def _is_int(value: object) -> bool:
    """True for real integers only."""
    return isinstance(value, int) and not isinstance(value, bool)  # bool is an int in Python


def _is_number(value: object) -> bool:
    """True for int or float, not bool."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_valid_hostname(value: object) -> bool:
    """Lowercase DNS name, 2+ labels, at most 253 characters."""
    return isinstance(value, str) and len(value) <= _MAX_HOSTNAME_LENGTH and bool(_HOSTNAME_RE.match(value))


# --- shiftctl.yaml ---


def load_config(path: Path) -> Config:
    """Load shiftctl.yaml; raises ConfigError with every problem."""
    # Parse the file
    data, issue = _load_yaml(path)
    if issue is not None:
        raise ConfigError([issue])
    if not isinstance(data, dict):
        raise ConfigError([Issue(path, None, "invalid_config", "top level must be a mapping")])

    # Collect problems instead of stopping at the first one
    issues: list[Issue] = []

    def bad(message: str) -> None:
        """Record one config problem."""
        issues.append(Issue(path, None, "invalid_config", message))

    def section(name: str) -> dict[str, Any]:
        """Return a top-level section, or {} if it isn't a mapping."""
        value = data.get(name)
        if not isinstance(value, dict):
            bad(f"{name} must be a mapping")
            return {}
        return value

    # Reject unknown top-level keys
    for key in sorted(set(data) - {"api", "cdns", "defaults", "health", "apply"}, key=str):
        bad(f"unknown key {key!r}")

    # Validate api section
    api = section("api")
    base_url = api.get("base_url")
    parsed = urlparse(base_url) if isinstance(base_url, str) else None
    if parsed is None or parsed.scheme not in ("http", "https") or not parsed.netloc:
        bad("api.base_url must be an http(s) URL")
    token_env = api.get("token_env", DEFAULT_TOKEN_ENV)
    if not isinstance(token_env, str) or not token_env.strip():
        bad("api.token_env must be a non-empty environment variable name")
    timeout = api.get("timeout_seconds")
    if not _is_number(timeout) or timeout <= 0:
        bad("api.timeout_seconds must be a number > 0")

    # Validate cdns list
    cdns = data.get("cdns")
    if not isinstance(cdns, list) or not cdns or not all(isinstance(c, str) and c for c in cdns):
        bad("cdns must be a non-empty list of CDN names")
        cdns = []
    elif len(set(cdns)) != len(cdns):
        bad("cdns must not contain duplicates")

    # Validate defaults section
    defaults = section("defaults")
    default_max_step = defaults.get("max_step")
    if not _is_int(default_max_step) or not 1 <= default_max_step <= 100:
        bad("defaults.max_step must be an integer from 1 to 100")

    # Validate health section
    health = section("health")
    max_error_ratio = health.get("max_error_ratio")
    if not _is_number(max_error_ratio) or not 0 <= max_error_ratio <= 1:
        bad("health.max_error_ratio must be a number from 0 to 1")
    min_requests = health.get("min_requests")
    if not _is_int(min_requests) or min_requests < 0:
        bad("health.min_requests must be an integer >= 0")
    soak_seconds = health.get("soak_seconds")
    if not _is_number(soak_seconds) or soak_seconds < 0:
        bad("health.soak_seconds must be a number >= 0")

    # Validate apply section
    apply = section("apply")
    concurrency = apply.get("concurrency")
    if not _is_int(concurrency) or concurrency < 1:
        bad("apply.concurrency must be an integer >= 1")

    # Stop if anything was wrong
    if issues:
        raise ConfigError(issues)

    # Build the typed config
    return Config(
        api=ApiConfig(
            base_url=str(base_url).rstrip("/"),
            token_env=str(token_env),
            timeout_seconds=float(timeout),
        ),
        cdns=tuple(cdns),
        default_max_step=int(default_max_step),
        health=HealthConfig(
            max_error_ratio=float(max_error_ratio),
            min_requests=int(min_requests),
            soak_seconds=float(soak_seconds),
        ),
        concurrency=int(concurrency),
    )


# --- desired/*.yaml ---


def load_desired(directory: Path, config: Config) -> DesiredState:
    """Load every *.yaml / *.yml in directory, collecting all issues."""
    state = DesiredState()

    # Check the directory exists
    if not directory.is_dir():
        state.issues.append(Issue(directory, None, "missing_directory", "desired-state directory not found"))
        return state

    # Find YAML files in a stable order
    state.files = sorted(
        (p for p in directory.iterdir() if p.is_file() and p.suffix in (".yaml", ".yml")),
        key=lambda p: p.name,
    )
    if not state.files:
        state.issues.append(Issue(directory, None, "no_desired_files", "no *.yaml files found"))
        return state

    # Validate each file, tracking hostnames across all files
    first_seen: dict[str, Path] = {}
    for path in state.files:
        _validate_file(path, config, first_seen, state)
    return state


def _validate_file(path: Path, config: Config, first_seen: dict[str, Path], state: DesiredState) -> None:
    """Validate one desired-state file and its policies."""
    # Parse the file and check its shape
    data, issue = _load_yaml(path)
    if issue is not None:
        state.issues.append(issue)
        return
    if not isinstance(data, dict):
        state.issues.append(Issue(path, None, "invalid_file", "top level must be a mapping with owner and policies"))
        return

    # Reject unknown top-level keys
    for key in sorted(set(data) - _FILE_KEYS, key=str):
        state.issues.append(Issue(path, None, "unknown_key", f"unknown key {key!r}"))

    # Check owner
    owner = data.get("owner")
    owner_ok = isinstance(owner, str) and bool(owner.strip())
    if not owner_ok:
        state.issues.append(Issue(path, None, "missing_owner", "owner must be a non-empty string"))

    # Check policies list
    policies = data.get("policies")
    if not isinstance(policies, list) or not policies:
        state.issues.append(Issue(path, None, "invalid_policies", "policies must be a non-empty list"))
        return

    # Validate each policy (even without an owner, so one run reports everything)
    for index, raw in enumerate(policies):
        policy = _validate_policy(path, index, raw, config, first_seen, state.issues)
        if policy is not None and owner_ok:
            state.policies.append(
                Policy(policy.hostname, str(owner).strip(), path, policy.weights, policy.max_step)
            )


def _validate_policy(
    path: Path,
    index: int,
    raw: object,
    config: Config,
    first_seen: dict[str, Path],
    issues: list[Issue],
) -> Policy | None:
    """Validate one policy; returns a Policy (owner set by the caller) or None."""
    # Check the policy is a mapping
    if not isinstance(raw, dict):
        issues.append(Issue(path, None, "invalid_policy", f"policy #{index + 1} must be a mapping"))
        return None

    # Remember where this policy's issues start; label issues by hostname
    start = len(issues)
    hostname = raw.get("hostname")
    label = hostname if isinstance(hostname, str) and hostname else f"policy #{index + 1}"

    def bad(code: str, message: str) -> None:
        """Record one problem for this policy."""
        issues.append(Issue(path, label, code, message))

    # Reject unknown keys
    for key in sorted(set(raw) - _POLICY_KEYS, key=str):
        bad("unknown_key", f"unknown key {key!r}")

    # Check hostname format
    if not is_valid_hostname(hostname):
        bad("invalid_hostname", "hostname must be a lowercase DNS name (labels of a-z, 0-9 and '-', at least two labels)")

    # Reject duplicate hostnames across all files
    if isinstance(hostname, str) and hostname:
        if hostname in first_seen:
            bad("duplicate_hostname", f"hostname already defined in {first_seen[hostname]}")
        else:
            first_seen[hostname] = path

    # Check weights is a mapping
    weights = raw.get("weights")
    if not isinstance(weights, dict) or not weights:
        bad("invalid_weights", "weights must be a non-empty mapping of CDN to weight")
        weights = {}

    # Check each weight: known CDN, integer, 0-100
    all_int = True
    for cdn, value in weights.items():
        if cdn not in config.cdns:
            bad("unknown_cdn", f"unknown CDN {cdn!r} (allowed: {', '.join(config.cdns)})")
        if not _is_int(value):
            all_int = False
            bad("weight_not_integer", f"weight for {cdn!r} must be an integer, got {value!r}")
        elif not 0 <= value <= 100:
            bad("weight_out_of_range", f"weight for {cdn!r} must be from 0 to 100, got {value}")

    # Check weights sum to 100 (only if all are integers, to avoid noise)
    if weights and all_int:
        total = sum(weights.values())
        if total != 100:
            bad("weights_sum", f"weights must sum to 100, got {total}")

    # Check max_step (default applied when missing)
    raw_max_step = raw.get("max_step", config.default_max_step)
    max_step = raw_max_step if _is_int(raw_max_step) and 1 <= raw_max_step <= 100 else None
    if max_step is None:
        bad("max_step_out_of_range", f"max_step must be an integer from 1 to 100, got {raw_max_step!r}")

    # Build the normalized policy only if nothing was wrong
    if len(issues) > start or max_step is None:
        return None
    return Policy(
        hostname=str(hostname),
        owner="",
        source=path,
        weights={cdn: int(weights.get(cdn, 0)) for cdn in config.cdns},
        max_step=max_step,
    )
