# Agent Guide

## Architecture
- **Python CLI Application (`shiftctl`)**: A command-line tool (`plan` and `apply` subcommands) for safe, step-by-step multi-CDN (`Content Delivery Network`) traffic weight shifting (`alpha`, `bravo`, `charlie`) governed by `shiftctl.yaml` and desired-state `YAML` (`YAML Ain't Markup Language`) files (`desired/*.yaml`).
- **Mock Upstream API**: `mock_traffic_api.py` runs locally on `http://127.0.0.1:8080` (configurable port/scenario), simulating paginated `GET /v1/records` (`MAX_PAGE_SIZE = 2`), single-record `GET` with `ETag` (`Entity Tag`), optimistic-concurrency `PUT` with `If-Match` and `change_id`, `GET /v1/health/{hostname}`, rate limiting (`429` with `Retry-After`), transient `503` errors, and scenarios (`happy`, `degraded`, `list-outage`, `chaos`) plus `/_admin/*` endpoints.
- **Core Pipeline**: Config & strict validation -> Paginated rate-limited/retrying HTTP (`Hypertext Transfer Protocol`) client -> Deterministic step planner with checksum (`plan.json`) -> Concurrent per-hostname applier with soak, health gate, rollback, signal handling, JSON (`JavaScript Object Notation`) logs on `stderr` (`Standard Error`), and Prometheus (`Prometheus Monitoring Format`) `--metrics-file`.

## Workspace Boundaries & Security
- **Root Directory Lock**: All file reads, writes, edits, and shell commands are strictly restricted to the current project root directory (`./`) and the provided assignment files/fixtures.
- **Original Team Files Untouched**: Never modify, overwrite, move, or delete original team-provided files (`BRIEF.md`, `mock_traffic_api.py`, `shiftctl.yaml`, `desired/*.yaml`, `testdata/**`). All new code goes into new modules/files (`shiftctl/`, `tests/`, `pyproject.toml`, `README.md`, `.gitignore`).
- **No External Deletions or Modifications**: Never delete, truncate, or modify any files, directories, virtual environments, or configs outside the project root directory.
- **Scope Verification**: Before executing any file-system tool or shell command, verify that the target path resolves strictly within the project folder.
- **Secret Handling**: Read the API (`Application Programming Interface`) token only from the environment variable named in `shiftctl.yaml` (`token_env`, default `SHIFTCTL_TOKEN`). Never log tokens or accept tokens as CLI (`Command-Line Interface`) flags.

## Developer Commands
Run from the project root with Python 3.11+. The README must work on a clean machine, so document a full setup:
- **Setup** (decision confirmed: use the project-local `.venv`; never install into the global/Homebrew Python): `python3.11+ -m venv .venv && .venv/bin/pip install -e '.[dev]'` (runtime deps: `PyYAML` only; HTTP via stdlib `urllib`; dev deps: `pytest`). On this machine the system `python3` is 3.9, so the venv is built from `/opt/homebrew/bin/python3.15`. `pyproject.toml` declares a `shiftctl` console script; `shiftctl/__main__.py` enables `python -m shiftctl`.
- **Start Mock API (`happy`)**: `python3 mock_traffic_api.py --scenario happy --port 8080` (stdlib only; no venv needed; it accepts only the token `dev-token`)
- **Plan**: `SHIFTCTL_TOKEN=dev-token .venv/bin/shiftctl plan --config shiftctl.yaml --desired ./desired --out plan.json`
- **Dry-Run Apply**: `SHIFTCTL_TOKEN=dev-token .venv/bin/shiftctl apply --config shiftctl.yaml --plan plan.json --dry-run`
- **Apply with Metrics**: `SHIFTCTL_TOKEN=dev-token .venv/bin/shiftctl apply --config shiftctl.yaml --plan plan.json --metrics-file metrics.prom`
- **Run All Tests**: `.venv/bin/pytest`

## Coding Standards
- **Python Version**: Python 3.11+ strictly.
- **Type Hints**: All functions and methods MUST use type annotations for parameters and return types (e.g., `def compute_steps(current: dict[str, int], target: dict[str, int], max_step: int) -> list[dict[str, int]]:`).
- **Code Comments (short hints only)**: Comments help a reader find their way; they don't explain the code. Keep every `.py` file (including tests) to this structure:
  - A one-line module docstring saying what the file is for.
  - Section markers to group longer files: `# --- <Section> ---`.
  - A one-line docstring on every function and class (private helpers included).
  - A short block comment above each logical block inside a function, so the steps read like an outline (e.g. `# Validate api section`, `# Check weights`, `# Reject duplicate hostnames`). One line each.
  - Inline comments only for a non-obvious *why* (e.g. `# bool is an int in Python`), one line each.
  - Tests: a descriptive test name replaces the docstring; add block comments (e.g. `# Arrange: two files with the same hostname`, `# Expect one duplicate issue`) in tests longer than a few lines.
  - Don't restate what the code does, write multi-paragraph docstrings, or quote the brief. A temporary stub may carry a one-line note such as `# Phase 4`.
- **Error Handling**: Never use bare `except:` blocks. Catch explicit exceptions and handle HTTP (`Hypertext Transfer Protocol`) status codes accurately:
  - `429`: wait `Retry-After`, then retry (counts toward the retry cap).
  - `5xx` (`500`/`502`/`503`/`504`) and timeouts: exponential backoff + jitter, capped at 5 attempts with a maximum 8 s delay (confirmed).
  - `401`: fatal pre-check failure (bad/missing token) -> exit `1`, no writes.
  - `404` on `GET` during `apply`: record vanished -> hostname needs a person (exit `3`).
  - `412`: stop that hostname, never overwrite; `422`/`428`: bug or bad plan, no retry.
  - Other `4xx`: no retry.
- **Non-Idempotent Writes**: Never blindly retry a `PUT` after a `5xx`/timeout. Re-`GET` the record first: if `weights == step` and `updated_by == change_id`, the write landed (treat as success, use new `ETag`); if unchanged at our `version`, retry the `PUT`; otherwise treat as a conflict.
- **Determinism & Safety**: `apply` never computes new plans on its own, verifies `plan.json` checksums before running, enforces up to `apply.concurrency` parallel hostnames with sequential steps per hostname, and returns the highest applicable exit code (`0`, `1`, `2`, `3`, or `130`).

## Failure-Mode & Design Rules
Assessment criterion #1 is behaviour when the API, health data, or other people misbehave. These rules are mandatory:
- **`chaos` scenario**: 20% of `PUT`s are applied then answered `504`. Handle via the Non-Idempotent Writes rule; a falsely reported conflict is a bug.
- **`list-outage` scenario**: if pagination fails after retries, `plan` exits `1` and writes no plan file (never a partial plan).
- **Step algorithm**: deterministic; `n = ceil(max_delta / max_step)` steps; each CDN moves `floor(delta / n)` or that plus 1 per step (never more than `max_step`), and the +1s in each step go to the CDNs furthest behind the linear path (largest remainder, ties by CDN name), forced ones first so the last step equals the target. (Rounding each interpolated step on its own was rejected: it breaks `max_step` in ~0.4% of random cases); assert no CDN moves more than `max_step` between consecutive steps and the last step equals the target. Must handle 3 CDNs (e.g. `web` drains `charlie` 10 -> 0).
- **Checksum**: SHA-256 over canonical JSON (`sort_keys=True`, `separators=(",", ":")`) of the plan body excluding the checksum field. Integrity only, not authenticity (document in README).
- **`change_id` format**: `<plan_id>/<hostname>/step-<n>`, rollback writes use `<plan_id>/<hostname>/rollback`; `plan_id` = first 12 hex chars of the checksum.
- **Health gate**: a pure function in `shiftctl/health.py`. A CDN fails when weight > 0, requests >= `min_requests`, and error ratio > `max_error_ratio`. **Decision (confirmed):** samples below `min_requests` pass the gate with a warning log (`insufficient_data`); the gate fails only when `requests >= min_requests` and `error_ratio > max_error_ratio`. Note: `status.streamco.example` gets only ~40 rpm and never reaches 500.
- **Rollback** (**decision confirmed**: single write, not reverse steps): a single write back to the starting weights using the `ETag` from our last successful write. If the rollback gets `412` or fails after retries -> hostname outcome `needs_person`, exit `3`, and print a clear `HUMAN ACTION REQUIRED` line with hostname, last known weights, and starting weights.
- **Signals**: `SIGINT`/`SIGTERM` set a shared `threading.Event`; all soak and backoff sleeps use `Event.wait()` so the run stops within a few seconds. No new steps start; in-flight requests finish; print last known weights per hostname; exit `130`.
- **Rate limiting & retry cap** (**decision confirmed**): one thread-safe token bucket shared by all workers at 4 req/s (below the mock's 5 req/s); retries capped at 5 attempts with a maximum 8 s backoff delay.
- **Dry-run**: reads only. Performs the version check and reports conflict / already-applied / would-apply per hostname.
- **Metrics names** (Prometheus conventions): `shiftctl_api_requests_total{method,status}`, `shiftctl_retries_total{reason}`, `shiftctl_step_duration_seconds` (histogram/summary), `shiftctl_hostname_results_total{outcome}`.

## Critical Constraints
- **Deadline & Scope**: Submission deadline is December 9, 2026 (`9. 12.`). Prioritize must-pass core requirements (`plan`, `apply`, validation, retries/rate limits, health gate, rollback, conflict handling, signals, logs/metrics, unit + integration tests, and `README.md`) before optional extras (crash resume, GitHub Actions CI (`Continuous Integration`), property-based tests).
- **No Cloud / No Record Creation**: Everything runs locally against the mock/fake API; `shiftctl` never creates or deletes hostname records and never modifies `unmanaged` live records.
- **Runtime Artifacts**: Do not commit `.venv/`, `__pycache__/`, `.pytest_cache/`, `*.pyc`, or temporary `plan.json` / `*.prom` files to Git (`Global Information Tracker`).

## Workflow Rules
- **Test-Driven Mindset**: Whenever adding or modifying validation, step planning, health gating, or apply/conflict logic, add or update corresponding tests under `tests/`.
- **No Destructive Mocking**: Do not silently bypass conflict checks, rate limits, or health gates in production code; use controlled fakes, fixtures, or `/_admin/reset` and `/_admin/drift` in tests.
- **Test Strategy** (**decision confirmed**: both): real `mock_traffic_api.py` tests for the key scenarios (`happy`, `degraded`, `list-outage`, `chaos`, conflict via drift), plus lightweight in-process fakes and unit tests for deterministic edge cases (`test_client.py`, health gate, planner, applier paths that are hard to trigger against the mock, such as a failed rollback).
- **Integration Test Harness**: A pytest fixture starts `mock_traffic_api.py` as a subprocess on a free port (pass `--port`, `--scenario`, and `--error-rate 0` where determinism matters), waits until it is ready, and calls `/_admin/reset` before each test. Tests use a temp config with `soak_seconds: 0`. Use `/_admin/drift` to create conflicts and `--scenario degraded` (video, bravo > 40) to trigger rollback.
- **Incremental Changes**: Keep changes focused and atomic per branch/milestone without refactoring unrelated files in the same step.
- **README Is a Living Document**: Phase 0 creates `README.md` with the structure in `## README.md Structure` below. Before a phase ends, update its section: status table, what was built, how to run/test it, and any decisions made. The phase-end summary to the user points to the updated section. Phase 6 only polishes and fills the final sections.
- **AI Mistake Log**: Whenever the AI's output is rejected or corrected, add a dated entry to `NOTES.md` (what was wrong, how it was noticed). This feeds the README section "What the AI got wrong".
- **Time Budget**: The brief allows 3-4 hours total and says to stop at 4. Respect the per-phase time boxes below; if a phase overruns, cut scope and record it in the README under what was left out.

## Version Control
- **Dedicated Branch Per Step & No Solo Commits**: Every step/phase must use its own branch (`feat/...`, `docs/...`), except Phase 0 (initial import on `main`). Never make solo commits on `main` or commit autonomously without asking the user first.
- **Commit Granularity**: Reviewers read the history, so prefer several small, logical commits per branch (e.g. implementation then tests) over one commit per phase.
- **Merge Strategy**: When a phase is done and approved, merge its branch into `main` with `git merge --no-ff` so each phase stays visible in history, then branch the next phase from the updated `main`.
- **AGENTS.md & NOTES.md**: Both are committed as evidence of the AI-assisted workflow. Commit checkbox updates together with the phase they belong to, not as separate noise commits.
- **Ask Before Commit & Next Step**: After finishing a step on its branch, pause and ask the user if they want to commit those changes and confirm moving to the next step/branch. Do not wait on a 30-minute timer—the user will confirm manually, while keeping active commit progression within a 4-hour session window.
- **Commit Message Format**: When the user approves committing, provide a concise Git commit message following `type(scope): message` format (e.g., `feat(cli): add plan and apply subcommands`, `feat(config): collect all desired validation errors`, `fix(applier): escalate failed rollback to exit code 3`, `test(apply): cover rollback and 412 conflict`).
- **Git Status**: Before suggesting commits or PRs (`Pull Requests`), inspect `git status` to ensure caches, virtual environments, or runtime artifacts are not staged and original team files remain untouched.

## Agent Workflow & Maintenance Rules
- **Task Tracking Protocol**: Before beginning any multi-step task, check the `## Current Plan & Tasks` section in this file. As you complete each individual sub-task or phase during your execution loop, update `AGENTS.md` to change `- [ ]` into `- [x]` for finished items.
- **Progress Visibility**: Always start your response by summarizing which step you are currently working on from the plan.

## README.md Structure
Created in Phase 0. The "Build phases" section lists what each phase must deliver (from `BRIEF.md`). It stays in the final README as a record of how the work was built, rewritten in past tense in Phase 6.

````markdown
# shiftctl: safe multi-CDN traffic shifting
One-paragraph summary (from BRIEF "Why this problem matters").

## Status
| Phase | Scope | State |   (rows for Phases 0-7, ticked as phases finish)

## Quick start            <- Phase 1, finished in Phase 6
## Usage & exit codes     <- Phase 1 (exit-code table from BRIEF)

## Build phases: what each must deliver (from BRIEF.md)
### Phase 0: Bootstrap
- .gitignore, provided files untouched, NOTES.md, this README.
### Phase 1: CLI skeleton
- `shiftctl plan --config --desired --out` / `shiftctl apply --config --plan [--dry-run] [--metrics-file]`
- stdout = readable plan + summary; stderr = JSON logs; exit codes 0/1/2/3/130, highest wins.
### Phase 2: Validation (BRIEF "Validation")
- Report every problem in one run with file + hostname; any error -> exit 1, no plan written.
- Rules: non-empty owner; valid lowercase DNS hostname, unique across files; weights only from `cdns`,
  integers 0-100, sum 100; max_step integer 1-100.
- Expected on testdata/desired-invalid: one (sum 90), img (unknown CDN delta), img (duplicate),
  Bad_Host..streamco.example (invalid name), dl (sum 0), cdn (110 / -10 out of range, max_step 0),
  tv (non-integer), no-owner.yaml (missing owner).
- "Hostname exists in live records" needs the API, so it is checked at plan time (Phase 4).
### Phase 3: API client (BRIEF "Calling the API")
- Timeout on every request; 429 -> wait Retry-After; 5xx/timeout -> backoff + jitter (5 attempts, max 8 s);
  other 4xx not retried; shared 4 req/s limiter; cursor pagination; token from env only.
### Phase 4: Planner (BRIEF "Planning")
- Follow next_cursor until null; missing CDN = 0; report unchanged / unmanaged;
  fewest steps = ceil(largest change / max_step), integers summing to 100; record version, start weights,
  steps, target; checksum; deterministic.
- Expected plan against the mock's seed data:
  | hostname | live -> target      | max_step | steps            |
  | api      | 100/0 -> 50/50      | 25       | 75/25, 50/50     |
  | video    | 80/20 -> 20/80      | 30       | 50/50, 20/80     |
  | web      | 60/30/10 -> 50/50/0 | 10       | 55/40/5, 50/50/0 |
  | status   | 100/0 -> 0/100      | 50       | 50/50, 0/100     |
  | search   | 70/30 -> 70/30      | -        | unchanged        |
  | legacy   | (no policy)         | -        | unmanaged        |
### Phase 5: Apply, health gate, observability (BRIEF "Applying", "Exit codes", "Observability")
- Version check (conflict / already applied); If-Match writes; change_id per plan/host/step; soak, then health gate;
  single-write rollback; 412 stops the hostname; concurrency limit with steps in order; one failure doesn't stop others;
  Ctrl-C/SIGTERM -> no new steps, print last known weights, exit 130.
- JSON logs for every write, health decision, retry and rollback; Prometheus metrics file.
- Expected scenario outcomes: happy -> exit 0; degraded -> video rolls back at 50/50 (bravo > 40), exit 2;
  drift -> conflict, exit 2; list-outage -> plan exits 1, no file; chaos -> no false conflicts;
  status host (~40 rpm < min_requests) -> passes with a warning.
### Phase 6: Finalize & verify
### Phase 7: Optional extras (resume, CI, property tests)

## Design & decisions     <- confirmed decisions (min_requests, rollback, retry/rate limit, test strategy), expanded per phase
## Testing                <- how to run; what each test file covers
## Observability          <- log fields, metric names
## Before production      <- Phase 6
## Left out               <- Phase 6 (+ any time-box cuts)
## Time spent             <- per phase, updated as we go
## What the AI got wrong  <- from NOTES.md, Phase 6
## Libraries used
````

## Current Plan & Tasks

- [x] **Phase 0: Repository Bootstrap (on `main`, ~5 min)**
  - [x] add `.gitignore`, and commit the untouched provided files (`BRIEF.md`, `mock_traffic_api.py`, `shiftctl.yaml`, `desired/`, `testdata/`) plus `AGENTS.md` as the initial commit
  - [x] Create empty `NOTES.md` (AI mistake log)
  - [x] Create `README.md` skeleton following `## README.md Structure` (all phase requirements filled in; later sections as placeholders)

- [x] **Phase 1: Workspace Skeleton & CLI Entrypoints (`feat/cli-skeleton`, ~20 min)**
  - [x] Create `pyproject.toml` (deps, `[dev]` extra, `shiftctl` console script, pytest config), `shiftctl/__init__.py`, and `shiftctl/__main__.py`
  - [x] Create starter `shiftctl/cli.py` with `plan` and `apply` subcommands, flags (`--config`, `--desired`, `--out`, `--plan`, `--dry-run`, `--metrics-file`), and exit-code wiring
  - [x] Update README: Phase 1 status, Quick start, Usage & exit codes

- [x] **Phase 2: Config Loader & Strict Validator (`feat/config-validation`, ~30 min)**
  - [x] Implement `shiftctl/config.py` to load `shiftctl.yaml` and `desired/*.yaml` and report all errors (file + hostname) without writing a plan on failure (reject bools/floats as weights; hostname must be valid lowercase DNS and unique across files)
  - [x] Add unit tests in `tests/test_validation.py` covering `desired/` and `testdata/desired-invalid/` (`bad.yaml`, `no-owner.yaml`), asserting every expected error is reported in one run
  - [x] Update README: Phase 2 status, validation behaviour, Testing section

- [x] **Phase 3: Resilient API Client (`feat/api-client`, ~35 min)**
  - [x] Implement `shiftctl/client.py` with env-var token lookup, per-request timeout, shared thread-safe rate limiter, `429` `Retry-After`, exponential backoff + jitter on `5xx`/timeouts with a documented cap, interruptible sleeps, cursor pagination, and `GET`/`PUT`/`health` methods
  - [x] Add unit tests in `tests/test_client.py` (in-process fake HTTP server): `429` then success, `5xx` retry cap reached, no retry on `4xx`, `401` fatal, pagination until `next_cursor` is null, persistent page failure surfaces an error
  - [x] Update README: Phase 3 status, retry/rate-limit design in Design & decisions

- [x] **Phase 4: Deterministic Planner (`feat/planner`, ~35 min)**
  - [x] Implement `shiftctl/planner.py` for `unchanged`/`unmanaged`/missing-host checks, minimal integer steps summing to `100` (3-CDN safe), starting `version`/weights, canonical-JSON SHA-256 checksum, and `plan.json` output; `plan` exits `1` with no file on `list-outage`
  - [x] Add unit tests in `tests/test_planner.py` (brief example `100/0 -> 75/25 -> 50/50`, `web` 3-CDN drain, step count = `ceil(max_delta / max_step)`, determinism, checksum tamper detection)
  - [x] Update README: Phase 4 status, step algorithm and checksum (integrity only) in Design & decisions, sample `plan` output

- [x] **Phase 5: Apply Engine, Health Gate & Observability (`feat/apply-engine`, ~70 min)**
  - [x] Implement `shiftctl/health.py` (pure health-gate function, incl. `< min_requests` decision) and `tests/test_health.py`
  - [x] Implement `shiftctl/observability.py` for structured JSON logs on `stderr` and Prometheus metrics on `--metrics-file`
  - [x] Implement `shiftctl/applier.py` and signal/exit-code handling (`0`, `1`, `2`, `3`, `130`) in `shiftctl/cli.py` (`--dry-run`, concurrency, version check, `If-Match`/`412` conflict, ambiguous-`504` re-read, `soak_seconds` health gate, single-write rollback, failed-rollback escalation with `HUMAN ACTION REQUIRED`, last-known-weights summary)
  - [x] Add integration tests in `tests/test_apply_scenarios.py` against the mock subprocess fixture: happy path (exit `0`), `degraded` rollback (exit `2`), `/_admin/drift` conflict (exit `2`), already-applied, `chaos` does not produce false conflicts, `list-outage` plan exits `1`; plus fake-API tests for failed rollback (exit `3`)
  - [x] Update README: Phase 5 status, health gate / rollback / signals decisions, Observability section (log fields, metric names)

- [x] **Phase 6: Finalize README & Pre-Deadline Verification (`docs/readme-and-tests`, ~30 min)**
  - [x] Finalize `README.md`: polish Quick start for a clean machine, Libraries used, rewrite "Build phases" in past tense, and fill Before production, Left out, Time spent, and `"What the AI got wrong"` (from `NOTES.md`)
  - [x] Run full `pytest` suite and end-to-end runs against every `mock_traffic_api.py` scenario (`happy`, `degraded`, `list-outage`, `chaos`) ahead of December 9, 2026

- [ ] **Phase 7: Optional Extras (Only After Core Works)**
  - [ ] Crash/resume support without weakening conflict detection
  - [x] GitHub Actions lint & test workflow
  - [ ] Property-based tests for step calculation
  - [ ] Update README: Phase 7 status and a note for each extra that was done
