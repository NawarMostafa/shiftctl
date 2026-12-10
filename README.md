# shiftctl: safe multi-CDN traffic shifting

Each public hostname of the streaming platform resolves through weighted DNS records that split traffic across CDNs (`alpha`, `bravo`, `charlie`). A weight change reaches viewers within one DNS TTL (about 60 seconds), so a bad change during a live event can move millions of viewers onto a broken path in about a minute. `shiftctl` plans weight changes from desired-state files kept in Git, then applies them in small steps. After each step it checks the receiving CDNs' health, rolls back if they fail, and never overwrites a change made by someone else.

> This README is a living document. Each build phase updates its own section when it finishes.

## Status

| Phase | Scope | State |
|---|---|---|
| 0 | Bootstrap: repository, `.gitignore`, `NOTES.md`, this README | Done |
| 1 | CLI skeleton: `plan` / `apply` subcommands and exit codes | Done (commands are stubs until Phases 2-5) |
| 2 | Config loader and strict validation | Done |
| 3 | Resilient API client | Done |
| 4 | Deterministic planner | Done |
| 5 | Apply engine, health gate, observability | Done |
| 6 | Finalize README and verify every scenario | Not started |
| 7 | Optional extras | Not started |

## Quick start

Requires Python 3.11 or later. Everything runs from the project root.

```sh
# 1. Install shiftctl into a project-local virtual environment
python3 -m venv .venv            # use python3.11+ explicitly if python3 is older
.venv/bin/pip install -e '.[dev]'

# 2. Start the mock Traffic API (standard library only, no venv needed)
python3 mock_traffic_api.py --scenario happy --port 8080

# 3. In another terminal: run the tests, then plan and apply
.venv/bin/pytest
export SHIFTCTL_TOKEN=dev-token
.venv/bin/shiftctl plan  --config shiftctl.yaml --desired ./desired --out plan.json
.venv/bin/shiftctl apply --config shiftctl.yaml --plan plan.json --dry-run
.venv/bin/shiftctl apply --config shiftctl.yaml --plan plan.json --metrics-file metrics.prom
```

_Use `soak_seconds: 0` in a copy of `shiftctl.yaml` for a fast local try; the provided value (3 s) makes `apply` take about 30 s._

## Usage & exit codes

```text
shiftctl plan  --config <shiftctl.yaml> --desired <dir> --out <plan.json>
shiftctl apply --config <shiftctl.yaml> --plan <plan.json> [--dry-run] [--metrics-file <path>]
```

- `plan` validates the desired state, reads the live records and writes a plan. It never writes to the API.
- `apply` executes only a reviewed plan; it never computes changes itself. `--dry-run` checks the plan against live state and prints what would happen, with no writes.
- stdout carries the readable plan and the final summary; stderr carries structured JSON logs.
- The API token is read only from the environment variable named by `api.token_env` (default `SHIFTCTL_TOKEN`). There is deliberately no flag for it.
- `python -m shiftctl ...` works the same as the `shiftctl` console script.
- Command-line usage errors exit 1 (invalid input), not argparse's default 2, because 2 means "partial run" here.

| Code | Meaning |
|---|---|
| 0 | Every hostname succeeded, was unchanged, or was already applied. |
| 1 | Input was invalid or a pre-check failed. The tool made no writes. |
| 2 | The run finished, but at least one hostname rolled back or was skipped as a conflict. |
| 3 | At least one hostname needs a person, for example after a failed rollback. |
| 130 | A signal interrupted the run. |

If more than one code applies, the highest is returned.

## Build phases: what each must deliver (from BRIEF.md)

### Phase 0: Bootstrap
- Git repository with `.gitignore` (no virtual environments, caches, `plan.json` or `*.prom`).
- Provided files committed untouched: `BRIEF.md`, `mock_traffic_api.py`, `shiftctl.yaml`, `desired/`, `testdata/`.
- `NOTES.md` (AI mistake log) and this README.

### Phase 1: CLI skeleton
- `shiftctl plan --config shiftctl.yaml --desired ./desired --out plan.json`
- `shiftctl apply --config shiftctl.yaml --plan plan.json [--dry-run] [--metrics-file <path>]`
- stdout: the readable plan and final summary. stderr: structured JSON logs.
- Exit codes 0 / 1 / 2 / 3 / 130; the highest applicable code wins.

### Phase 2: Validation (BRIEF "Validation")
- Report every problem in one run, each with its file and hostname. If any check fails, exit 1 and write no plan.
- Rules:
  - each file has a non-empty `owner`;
  - each `hostname` is a valid lowercase DNS name and appears once across all files;
  - `weights` use only CDNs from `cdns`, each weight is an integer from 0 to 100, and they sum to 100;
  - `max_step`, if set, is an integer from 1 to 100 (otherwise `defaults.max_step` applies).
- Expected errors for `testdata/desired-invalid/`:

  | File | Hostname | Expected error |
  |---|---|---|
  | `bad.yaml` | `one.streamco.example` | weights sum to 90, not 100 |
  | `bad.yaml` | `img.streamco.example` | unknown CDN `delta` |
  | `bad.yaml` | `img.streamco.example` | duplicate hostname |
  | `bad.yaml` | `Bad_Host..streamco.example` | invalid DNS name (uppercase, underscore, empty label) |
  | `bad.yaml` | `dl.streamco.example` | weights sum to 0, not 100 |
  | `bad.yaml` | `cdn.streamco.example` | `alpha` 110 and `bravo` -10 out of range; `max_step` 0 out of range |
  | `bad.yaml` | `tv.streamco.example` | non-integer weights (50.5 / 49.5) |
  | `no-owner.yaml` | - | missing `owner` |

- "Each desired hostname exists in the live records" needs the API, so it is checked at plan time (Phase 4).

### Phase 3: API client (BRIEF "Calling the API")
- A timeout on every request (`api.timeout_seconds`).
- `429`: wait for `Retry-After`, then retry.
- `5xx` and timeouts: exponential backoff with jitter, at most 5 attempts and at most 8 s between them.
- Other `4xx`: no retry. `401` is a fatal pre-check failure.
- One rate limiter shared by all parallel workers, at 4 requests per second (the mock allows about 5).
- Follow `next_cursor` until it is null (the server returns at most 2 records per page).
- Token read only from the variable named in `token_env`; never logged, never a flag.

### Phase 4: Planner (BRIEF "Planning")
- Read every live record; a CDN missing from the desired weights means weight 0.
- Report `unchanged` hostnames, and `unmanaged` live records (never changed).
- Fewest steps: `ceil(largest change / max_step)`. Each step uses integer weights that sum to 100 and changes no CDN by more than `max_step`.
- Record, for each hostname, the starting `version`, the starting weights, the steps and the target.
- Protect `plan.json` with a checksum that `apply` verifies. Planning is deterministic.
- Expected plan against the mock's seed data:

  | Hostname | Live -> target | `max_step` | Steps |
  |---|---|---|---|
  | `api.streamco.example` | 100/0 -> 50/50 | 25 | 75/25, 50/50 |
  | `video.streamco.example` | 80/20 -> 20/80 | 30 | 50/50, 20/80 |
  | `web.streamco.example` | 60/30/10 -> 50/50/0 | 10 | 55/40/5, 50/50/0 |
  | `status.streamco.example` | 100/0 -> 0/100 | 50 | 50/50, 0/100 |
  | `search.streamco.example` | 70/30 -> 70/30 | 25 | unchanged |
  | `legacy.streamco.example` | no policy | - | unmanaged |

### Phase 5: Apply, health gate, observability (BRIEF "Applying", "Exit codes", "Observability")
- For each hostname:
  1. Read the record. If its `version` differs from the plan, skip it as a conflict, unless the live weights already equal the target (then report it as already applied).
  2. Write each step with `If-Match` and a `change_id` that identifies the plan, the hostname and the step.
  3. After each step, wait `soak_seconds`, then run the health gate.
  4. If the gate fails, roll back to the starting weights.
  5. On `412`, stop changing that hostname. Never overwrite a change you did not make.
- Up to `apply.concurrency` hostnames in parallel, with the steps for one hostname strictly in order. One hostname's failure doesn't stop the others.
- Ctrl-C / SIGTERM: start no new steps, stop within a few seconds, print the last known weights of each hostname, exit 130.
- JSON logs for every write, health decision, retry and rollback, with hostname, step and `change_id`.
- `--metrics-file`: Prometheus text format with API requests by method and status, retries by reason, step duration, and hostname results by outcome.
- Expected scenario outcomes:

  | Scenario | Expected result |
  |---|---|
  | `happy` | every hostname succeeds, exit 0 |
  | `degraded` | `video` rolls back at 50/50 (bravo above 40 returns 8% 5xx), exit 2 |
  | drift via `/_admin/drift` | that hostname is skipped as a conflict, exit 2 |
  | `list-outage` | `plan` exits 1 and writes no plan file |
  | `chaos` | ambiguous `504` writes are detected by re-reading; no false conflicts |
  | `status` host | about 40 requests a minute, below `min_requests`: passes with a warning |

### Phase 6: Finalize & verify
- Run the full test suite and every mock scenario end to end; finish this README.

### Phase 7: Optional extras
- Resume a crashed `apply` without weakening conflict detection; GitHub Actions lint and test workflow; property-based tests for the step calculation.

## Design & decisions

Confirmed before implementation; each is expanded as its phase lands.

- **Samples below `min_requests`:** pass with a warning log. The gate fails only when a CDN has weight above 0, at least `min_requests` requests, and an error ratio above `max_error_ratio`.
- **Rollback:** one write straight back to the starting weights, not reverse steps. If the rollback fails after retries, the hostname is marked as needing a person and the run exits 3.
- **Retries and rate limit:** at most 5 attempts, backoff capped at 8 s, and a shared limit of 4 requests per second.
- **Test strategy:** the real `mock_traffic_api.py` for the key scenarios, plus lightweight in-process fakes and unit tests for deterministic edge cases.
- **Validation (Phase 2, `shiftctl/config.py`):** every problem is collected before exiting, so one run shows everything to fix. Each line names the file and hostname, and each issue carries a stable `code` that the tests assert on. Errors go to stderr, so stdout stays free for the plan. Beyond the brief's rules, validation is deliberately strict:
  - duplicate YAML keys are rejected; PyYAML would otherwise silently keep the last one, so `{alpha: 50, alpha: 50}` would become `{alpha: 50}`;
  - `true`/`false` and floats such as `50.0` are not accepted as integer weights (in Python a bool is an int);
  - unknown keys are flagged, which catches typos like `max_steps`;
  - `shiftctl.yaml` itself is validated (types and ranges), and `api.token_env` defaults to `SHIFTCTL_TOKEN` when omitted.
- **Validated policies are normalized:** weights cover every configured CDN, with a missing CDN set to 0, and `max_step` has the default applied. The planner gets one consistent shape.
- **API client (Phase 3, `shiftctl/client.py`):** one `TrafficClient` and one `RateLimiter` are shared by all worker threads.
  - **Rate limit:** a thread-safe token bucket at 4 requests per second with no burst, so parallel hostnames together stay below the mock's 5 req/s.
  - **Retry cap:** at most 5 attempts per request, and `429`s count toward it. On `429`, it waits for `Retry-After` (capped at 60 s). On `5xx`, a timeout or a connection error, it backs off exponentially from 0.5 s with jitter (each delay is 50-100% of `min(8 s, 0.5 s x 2^(attempt-1))`).
  - **No retry** on other `4xx`. Errors are typed: `401` is `AuthError`, `404` is `NotFoundError`, `412` is `ConflictError` (carrying the current record), and anything else is `ApiError`.
  - **Writes are never retried blindly.** After a `5xx` or timeout, the client re-reads the record. If our `change_id` and weights are there, the write landed and its new `ETag` is used. If the record is unchanged at our `ETag`, the `PUT` is sent again. Anything else is a conflict. The `chaos` scenario relies on this.
  - **Pagination** follows `next_cursor` until it is null and raises on a failure, so a caller never sees a partial list. A repeated cursor is rejected.
  - **Interruptible waits:** every wait (rate limiter, backoff, `Retry-After`) uses a shared `threading.Event`, so Ctrl-C stops waiting at once (used in Phase 5).
  - **Token:** read only from the variable named by `token_env`; it never appears in `repr`.
  - **Hooks:** `on_request(method, status)` and `on_retry(reason, method, path, attempt, delay)` hooks give Phase 5 its logs and metrics without the client knowing about either.

- **Planner (Phase 4, `shiftctl/planner.py`):**
  - **Step algorithm: a basic move per step, plus an extra +1 where needed.** The number of steps is `n = ceil(largest change / max_step)`, the fewest the brief allows. The rest of the algorithm decides how to split each CDN's change into `n` integer moves.
    - **The basic move alone is not correct.** Each CDN's basic move per step is `base = floor(change / n)`. When a change doesn't divide evenly by `n`, base moves alone **don't reach the target and don't sum to 100**. Example: `alpha 60 / bravo 30 / charlie 10` to `alpha 45 / bravo 55 / charlie 0`, `max_step 10`:

      | | alpha | bravo | charlie | Sum |
      |---|---|---|---|---|
      | change | −15 | +25 | −10 | 0 |
      | `n` = ceil(25 / 10) | 3 | | | |
      | `base` = floor(change / 3) | −5 | +8 | −4 | **−1 per step** |
      | base moves only, after 3 steps | 45 ✓ | 54 ✗ | −2 ✗ | 97 ✗ |

      `floor` rounds down, so each step loses a little (here, 1 point per step), and the leftovers pile up.
    - **The extra +1s fix it.** Each CDN has `extra = change − base × n` leftover points: alpha 0, bravo 1, charlie 2. Each is handed out as a **+1 in one of the steps**. Every step gets exactly `per_step = −sum(base) = 1` of them, which brings the sum back to 100. Every CDN's move is then either `base` or `base + 1`, and both are ≤ `max_step` because `|change| / n ≤ max_step`, so **rounding can never break the `max_step` rule**.
    - **Who gets the +1 in each step:** two rules, in order.
      1. **Forced:** a CDN whose leftover +1s equal the steps left must take one now, or it can't reach its target.
      2. **Most behind:** the remaining +1s go to the CDNs furthest from the ideal straight line, measured as `behind = straight-line value − value with base only`. This is largest-remainder rounding. Ties go to the CDN name that sorts first.

      | Step | Forced? | behind (with base only) | Gets +1 | alpha | bravo | charlie | Sum |
      |---|---|---|---|---|---|---|---|
      | start | | | | 60 | 30 | 10 | 100 |
      | 1 | – | bravo 38.33 − 38 = 0.33; **charlie** 6.67 − 6 = **0.67** | charlie | 55 | 38 | 7 | 100 |
      | 2 | – | **bravo** 46.67 − 46 = **0.67**; charlie 3.33 − 3 = 0.33 | bravo | 50 | 47 | 3 | 100 |
      | 3 | **charlie** (1 left, 1 step left) | – | charlie | **45** | **55** | **0** | 100 |

      Moves per step: alpha 5/5/5, bravo 8/9/8, charlie 3/4/3. Each is ≤ `max_step` 10, every step sums to 100, and the last step is exactly the target. Weights move in one direction only, so they always stay between start and target, inside 0-100.
    - **Why not just round each step of the straight line?** That was the first design, and it was written in AGENTS.md. Rounding each step **on its own** can round one step down and the next one up for the same CDN, which makes that CDN move `max_step + 1`. Running 200,000 random changes through the rule check found 838 failures (about 0.4%), for example `alpha 68 / bravo 23 / charlie 9 / delta 0` to `alpha 33 / bravo 53 / charlie 0 / delta 14` with `max_step 4`, where alpha moves 5 in step 5. The base-plus-extra approach had 0 failures on the same cases. `compute_steps` still re-checks every rule and raises if one is ever broken, and `tests/test_planner.py` runs 20,000 random changes as a guard (see "What the AI got wrong").
  - **Live state:** a desired hostname missing from the live records stops the plan (exit 1, no file), the same as a validation error. The plan keeps the record's own CDNs, plus any the target turns on. It doesn't add unused `charlie: 0` entries to `api`.
  - **Plan file:** each hostname records `version`, `start`, `steps`, `target`, `max_step`, `owner` and `source` (the file name only). Unchanged hostnames have `steps: []`. Unmanaged records are listed with their weights. There are no timestamps, so the same inputs always produce a byte-identical plan.
  - **Checksum:** SHA-256 over canonical JSON (`sort_keys`, compact separators) of everything except `checksum`. `plan_id` is its first 12 hex characters. The checksum detects edits and corruption, but it is **not** a signature: anyone can recompute it. As a second line of defence, `load_plan` re-checks every step rule, so even a hand-edited plan with a recomputed checksum can't skip `max_step`. Signing (e.g. HMAC with a CI-held key) is listed under Before production.
  - **No partial plan:** the file is written to a temp file and renamed into place, and only after every record was read and every step computed. If paging fails (`list-outage`), `plan` exits 1 and writes nothing.

Sample `plan` output against the mock:

```text
Plan fadeb7b6ad82: 4 to change, 1 unchanged, 1 unmanaged

api.streamco.example  (team-playback, playback.yaml, version 1, max_step 25)
  start   alpha 100 / bravo 0
  step 1  alpha 75 / bravo 25
  step 2  alpha 50 / bravo 50
...
web.streamco.example  (team-web, web.yaml, version 1, max_step 10)
  start   alpha 60 / bravo 30 / charlie 10
  step 1  alpha 55 / bravo 40 / charlie 5
  step 2  alpha 50 / bravo 50 / charlie 0

search.streamco.example: unchanged (alpha 70 / bravo 30)
legacy.streamco.example: unmanaged, never changed (alpha 100)

wrote plan.json
```

- **Apply (Phase 5, `shiftctl/applier.py`, `shiftctl/health.py`):** each hostname goes through:
  1. **Version check:** read the record. If its weights already equal the target, the outcome is `already_applied`. If its `version` differs from the plan, it's `conflict` and nothing is written.
  2. **Write each step** with `If-Match` (the ETag from the read, then from our own last write) and `change_id` `<plan_id>/<hostname>/step-<n>`.
  3. **Soak, then health:** wait `soak_seconds` (an interruptible wait), read health, run the pure gate in `health.py`.
  4. **Rollback on failure:** a single write back to the starting weights with `change_id` `<plan_id>/<hostname>/rollback`, using the ETag from our last successful write.
- **Health gate (`evaluate_health`, a pure function):** a CDN **fails** only when its weight is above 0, it served at least `min_requests` requests, and its 5xx ratio is above `max_error_ratio`. Weight 0 is `no_traffic`. **Fewer than `min_requests` is `insufficient_data`: it passes, with an `insufficient_data` warning log.** This is the confirmed decision: blocking every low-traffic hostname forever (e.g. `status`, about 40 req/min) would make the tool unusable for them, and a tiny sample is noise. The warning keeps it visible. A CDN missing from the health data counts as 0 requests.
- **Rollback is one write, not reverse steps.** When the gate fails, traffic is already hurting viewers, so the fastest way back to a known-good split wins. Reverse steps would keep traffic on the broken CDN for several more soak periods. The rollback uses `If-Match` too: if someone changed the record in the meantime, we don't overwrite them.
- **When a person is needed (exit 3):** the rollback write fails (412, or retries exhausted), the record disappeared (404), or an unexpected error happened mid-hostname. The run logs `rollback_failed` at level `critical`, and prints on **both** stderr and the stdout summary:
  `HUMAN ACTION REQUIRED: <hostname>: <what happened>. Last known weights: ... Starting weights: ...`
- **Other failure choices:**
  - A step write that fails after retries rolls back, because earlier steps may already be live.
  - Health data that can't be read also rolls back; we never move on without a health check.
  - A step write answered with 412 stops the hostname **without** a rollback: someone else changed the record, and a rollback would overwrite them.
  - A record that can't be read at the start is `failed` (exit 2, nothing written).
- **Exit codes per outcome:**
  - 0: `succeeded`, `unchanged`, `already_applied`, `would_apply`.
  - 2: `conflict`, `rolled_back`, `failed`.
  - 3: `needs_person`.
  - 130: `interrupted`.
  - The highest wins, and any signal makes it at least 130.
- **Concurrency:** a thread pool of `apply.concurrency` workers. Each hostname is one task, so its steps run strictly in order. Every worker catches its own errors, so one hostname never stops the others. All workers share one client, so the 4 req/s limit covers the whole run.
- **Signals:** SIGINT and SIGTERM only set a shared `threading.Event`.
  - Workers check it before each step.
  - Every wait (soak, backoff, `Retry-After`, the rate limiter) is `Event.wait()`, so it ends at once.
  - A request already in flight finishes; the worst case is one request timeout (5 s).
  - Hostnames not yet started are reported as `interrupted` with their planned weights. The summary prints the last known weights of every hostname, and the exit code is 130.
  - The main thread polls the workers, so it stays free to handle the signal. Tested with real signals sent to a subprocess: it stops in under 8 s, with no step started after the signal.
- **Pre-checks (exit 1, no writes):** invalid config, a plan that fails its checksum or step rules, a missing token, and one read of the first hostname to prove the token works (401). Only then do writes start.
- **Dry run:** the same version check, no writes. It reports `would_apply`, `already_applied` or `conflict` per hostname, with the same exit-code rules.

## Testing

Run everything with `.venv/bin/pytest`.

| Test file | Covers |
|---|---|
| `tests/test_cli.py` | argument parsing for `plan` / `apply`, "highest exit code wins", usage errors exit 1 (never 2), no `--token` flag |
| `tests/test_validation.py` | provided `shiftctl.yaml` and `desired/` load cleanly; `testdata/desired-invalid/` yields exactly the 11 expected issues in one run; hostname rules; bools/floats, duplicate hostnames across files, duplicate YAML keys, YAML syntax errors, empty or missing directory, unknown keys; invalid `shiftctl.yaml` reports every field; `plan` exits 1 and writes no file |
| `tests/test_client.py` | against an in-process fake: token from the environment only, `429` then success, the `5xx` cap (exactly 5 attempts), timeouts, each `4xx` mapped to a typed error with no retry (`401` auth, `404` not found), backoff bounds, Ctrl-C cutting a backoff short, pagination until `null`, a failing page with no partial list, a repeated cursor, `If-Match` and `change_id` on `PUT`, `412` as a conflict, an ambiguous `504` that landed (success), a `503` that didn't land (sent again), a foreign change after a `5xx` (conflict), and the rate limiter across threads. Against the real mock: all 6 records despite 20% `503`s, `list-outage` raising, a bad token, and `chaos` writes with no false conflict |
| `tests/test_planner.py` | the expected steps for api, video, web (3 CDNs) and status; unchanged; missing CDN = 0; ties by CDN name; 20,000 random changes keep every rule with the fewest steps; the seed-data plan matches the table above; determinism; an unknown live hostname gives an issue; a plan file round-trip; an edited plan fails the checksum; a corrupted file; a recomputed checksum still fails the step rules. `plan` CLI against the real mock: exit 0 with a valid file, `list-outage` exits 1 with no file, a missing token exits 1 |
| `tests/test_health.py` | the gate's boundaries: exactly 2% passes, just above fails, exactly `min_requests` counts, fewer passes as `insufficient_data`, weight 0 never fails, one bad CDN fails the step, missing stats |
| `tests/test_observability.py` | JSON log lines with hostname, step and `change_id` context; Prometheus text with HELP/TYPE, labels and cumulative histogram buckets |
| `tests/test_apply_scenarios.py` | **real mock:** happy (exit 0, every target reached with our `change_id`, `search` and `legacy` untouched, metrics file), degraded (video rolled back to 80/20 in one write, the others succeed, exit 2), drift (conflict, the operator's change kept, exit 2), a second apply (`already_applied`, exit 0), chaos (an ambiguous 504 happens, still exit 0 with no conflict), dry run (no writes at all, conflict detected), a tampered plan and a bad token (exit 1, nothing written). **Fake API:** a failed rollback (exit 3, the `HUMAN ACTION REQUIRED` line with last known and starting weights), a vanished record (exit 3), 412 on a step (conflict, no rollback), missing health data (rollback with the step's ETag). **Signals:** SIGINT and SIGTERM to a real subprocess (exit 130 in under 8 s, no new step) |
| `tests/conftest.py` | fixtures: `fake_api` (a scripted in-process HTTP server) and `mock_server(scenario, error_rate)`, which starts `mock_traffic_api.py` on a free port and resets it |

## Observability

**Logs:** one JSON object per line on **stderr**; stdout carries only the plan and the final summary. Every line has `ts` (UTC), `level` and `event`. Lines written while working on a hostname also carry `hostname`, `step` (a number, or `"rollback"`) and `change_id`. The token is never logged.

| Event | Level | Extra fields |
|---|---|---|
| `apply_started` / `apply_finished` | info | `plan_id`, `dry_run`, `concurrency` / `exit_code` |
| `version_conflict` | warning | `version`, `planned` |
| `step_written` | info | `weights`, `version` |
| `write_conflict` / `write_failed` | warning / error | `updated_by` / `error` |
| `health_decision` | info (passed) / warning (failed) | `passed`, `cdns` (`weight`, `requests`, `errors_5xx`, `status` per CDN) |
| `insufficient_data` | warning | `cdn`, `requests`, `min_requests` |
| `health_unavailable` | error | `error` |
| `retry` | warning | `reason`, `method`, `path`, `attempt`, `delay_seconds` |
| `rollback_started` / `rolled_back` / `rollback_failed` | warning / warning / **critical** | `reason`, `weights`, `target` / `weights`, `version` / `error`, `weights` |
| `record_missing`, `read_failed`, `unexpected_error` | error | `error` |
| `hostname_result` | info (error for `needs_person`) | `outcome`, `weights`, `detail` |
| `signal_received` | warning | `signal` |

Example:
```json
{"ts": "2026-12-10T05:09:34.987+00:00", "level": "warning", "event": "health_decision", "hostname": "video.streamco.example", "step": 1, "change_id": "fadeb7b6ad82/video.streamco.example/step-1", "passed": false, "cdns": {"alpha": {"weight": 50, "requests": 250000, "errors_5xx": 250, "status": "ok"}, "bravo": {"weight": 50, "requests": 250000, "errors_5xx": 20000, "status": "fail"}}}
```

**Metrics:** with `--metrics-file`, Prometheus text format is written atomically at the end of the run, including after a failed API pre-check (e.g. 401) or a signal. Config, plan and token errors stop before any request is made, so no metrics file is written for them.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `shiftctl_api_requests_total` | counter | `method`, `status` (an HTTP code, or `timeout` / `connection`) | every API request attempt |
| `shiftctl_retries_total` | counter | `reason` (`rate_limited`, `server_error`, `timeout`, `connection`, `unconfirmed_write`) | retries |
| `shiftctl_step_duration_seconds` | histogram | – | one step: write, soak and health check |
| `shiftctl_hostname_results_total` | counter | `outcome` | final outcome per hostname |

`plan` also logs its `retry` events as JSON. Its validation errors stay as plain `error: <file>: <hostname>: <message>` lines, because they are meant for a person fixing YAML.

## Before production

_To be completed in Phase 6._

- Sign `plan.json` (e.g. HMAC or a CI signing key) so that `apply` can check *who* produced a plan, not only that it is intact.

## Left out

_To be filled in Phase 6, plus anything cut to stay within the time budget._

## Time spent

| Phase | Time |
|---|---|
| 0 | ~5 min |
| 1 | ~20 min |
| 2 | ~35 min |
| 3 | ~35 min |
| 4 | ~35 min |
| 5 | ~70 min |

## What the AI got wrong

_To be filled in Phase 6 from `NOTES.md`._

## Libraries used

- **PyYAML** (runtime): parses `shiftctl.yaml` and the desired-state files.
- **pytest** (development only): the test runner.
- Everything else is the Python standard library: `argparse` for the CLI and `urllib` for HTTP. Fewer dependencies mean fewer ways a clean-machine install can break.
