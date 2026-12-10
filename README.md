# shiftctl: safe multi-CDN traffic shifting

Each public hostname of the streaming platform resolves through weighted DNS records that split traffic across CDNs (`alpha`, `bravo`, `charlie`). A weight change reaches viewers within one DNS TTL (about 60 seconds), so a bad change during a live event can move millions of viewers onto a broken path in about a minute. `shiftctl` plans weight changes from desired-state files kept in Git, then applies them in small steps. After each step it checks the receiving CDNs' health, rolls back if they fail, and never overwrites a change made by someone else.

## Status

| Phase | Scope | State |
|---|---|---|
| 0 | Bootstrap: repository, `.gitignore`, `NOTES.md`, this README | Done |
| 1 | CLI skeleton: `plan` / `apply` subcommands and exit codes | Done |
| 2 | Config loader and strict validation | Done |
| 3 | Resilient API client | Done |
| 4 | Deterministic planner | Done |
| 5 | Apply engine, health gate, observability | Done |
| 6 | Finalize README and verify every scenario | Done |
| 7 | Optional extras | GitHub Actions CI done; resume and property tests left out |

All 130 tests pass (`.venv/bin/pytest`, about 60 s), and every mock scenario was run end to end (see [Phase 6](#phase-6-finalize--verify)).

## Quick start

Needs **Python 3.11 or later** and network access for the first `pip install`. Everything runs from the project root.

```sh
# 0. Check your Python. If `python3 --version` is older than 3.11, use a newer
#    interpreter explicitly below (e.g. python3.11, python3.12 or /opt/homebrew/bin/python3.13).
python3 --version

# 1. Install shiftctl into a project-local virtual environment (nothing is installed globally)
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'        # shiftctl + PyYAML, plus pytest for the tests
.venv/bin/shiftctl --version             # check: prints "shiftctl 0.1.0"

# 2. Run the tests (they start their own mock servers on free ports), and the linter
.venv/bin/pytest
.venv/bin/ruff check .

# 3. Terminal 1: start the mock Traffic API (standard library only, no venv needed)
python3 mock_traffic_api.py --scenario happy --port 8080

# 4. Terminal 2: plan, check, apply
export SHIFTCTL_TOKEN=dev-token          # the only token the mock accepts
.venv/bin/shiftctl plan  --config shiftctl.yaml --desired ./desired --out plan.json
.venv/bin/shiftctl apply --config shiftctl.yaml --plan plan.json --dry-run
.venv/bin/shiftctl apply --config shiftctl.yaml --plan plan.json --metrics-file metrics.prom
cat metrics.prom
```

- With the provided `soak_seconds: 3`, the real `apply` takes about 11 s. Press Ctrl-C during it to see the interrupt summary (exit 130).
- `apply` changes the mock's records. Restart the mock, or run `curl -X POST http://127.0.0.1:8080/_admin/reset`, before applying again; otherwise the hostnames report `already_applied`.
- Try the other scenarios by restarting the mock with `--scenario degraded`, `chaos` or `list-outage`, and a console edit with `curl -X POST -d '{"hostname":"api.streamco.example","weights":{"alpha":90,"bravo":10}}' http://127.0.0.1:8080/_admin/drift`.
- On Windows, use `.venv\Scripts\` instead of `.venv/bin/`. Signal handling was only tested on macOS/Linux.

### Project layout

| Path | Contents |
|---|---|
| `shiftctl/cli.py` | `plan` / `apply` subcommands, pre-checks, signal handling, exit codes |
| `shiftctl/config.py` | loads and strictly validates `shiftctl.yaml` and `desired/*.yaml` |
| `shiftctl/client.py` | API client: rate limiter, retries, pagination, safe non-idempotent writes |
| `shiftctl/planner.py` | step algorithm, plan building, checksum, `plan.json` read/write |
| `shiftctl/applier.py` | version check, step writes, soak, health gate, rollback, concurrency, summary |
| `shiftctl/health.py` | the health gate, a pure function |
| `shiftctl/observability.py` | JSON logs and Prometheus metrics |
| `shiftctl/exit_codes.py` | exit codes; the highest wins |
| `tests/` | unit, fake-API and real-mock tests (see [Testing](#testing)) |
| `.github/workflows/ci.yml` | CI: ruff, plus pytest on Python 3.11 / 3.12 / 3.13 |
| `AGENTS.md`, `NOTES.md` | the AI agent's working rules and the log of its mistakes |

Provided files, committed untouched: `BRIEF.md`, `mock_traffic_api.py`, `shiftctl.yaml`, `desired/`, `testdata/`.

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

## Build phases: what each delivered

The work was split into phases, each on its own branch and merged into `main` with `--no-ff`, so `git log --graph` shows one merge per phase. Each phase started from the requirements in `BRIEF.md`, listed here with what was built.

### Phase 0: Bootstrap
- Imported the provided files untouched, and added a `.gitignore` (virtual environments, caches, `plan.json`, `*.prom`).
- Created `AGENTS.md` (the agent's rules and plan), `NOTES.md` (the AI mistake log) and this README, with every phase's requirements written up front.

### Phase 1: CLI skeleton
- `shiftctl plan --config --desired --out` and `shiftctl apply --config --plan [--dry-run] [--metrics-file]`, using `argparse`.
- Exit codes 0 / 1 / 2 / 3 / 130 in `exit_codes.py`, where the highest wins. argparse's usage-error exit 2 is mapped to 1.
- `pyproject.toml` with the `shiftctl` console script; `python -m shiftctl` also works.

### Phase 2: Validation
- Every problem is reported in one run, each with its file and hostname. Any error means exit 1 and no plan.
- Rules:
  - each file has a non-empty `owner`;
  - each `hostname` is a valid lowercase DNS name and appears once across all files;
  - `weights` use only CDNs from `cdns`, each weight is an integer from 0 to 100, and they sum to 100;
  - `max_step`, if set, is an integer from 1 to 100.
- Verified against `testdata/desired-invalid/`: exactly these 11 errors, in one run.

  | File | Hostname | Error |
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

### Phase 3: API client
- A timeout on every request.
- `429` waits for `Retry-After`. `5xx` errors and timeouts back off exponentially with jitter: at most 5 attempts, at most 8 s between them.
- Other `4xx` are not retried.
- One 4 req/s rate limiter is shared by all workers.
- Cursor pagination with no partial results.
- The token is read only from the environment.
- Writes are never retried blindly (see [Design & decisions](#design--decisions)).

### Phase 4: Planner
- Reads every live record. A CDN missing from the desired weights means weight 0.
- Reports `unchanged` hostnames and `unmanaged` records.
- Uses the fewest steps, `ceil(largest change / max_step)`, with integer weights summing to 100.
- Records the starting `version`, the starting weights, the steps and the target.
- Writes a SHA-256 checksum that `apply` verifies. Planning is deterministic.
- Verified against the mock's seed data:

  | Hostname | Live -> target | `max_step` | Steps |
  |---|---|---|---|
  | `api.streamco.example` | 100/0 -> 50/50 | 25 | 75/25, 50/50 |
  | `video.streamco.example` | 80/20 -> 20/80 | 30 | 50/50, 20/80 |
  | `web.streamco.example` | 60/30/10 -> 50/50/0 | 10 | 55/40/5, 50/50/0 |
  | `status.streamco.example` | 100/0 -> 0/100 | 50 | 50/50, 0/100 |
  | `search.streamco.example` | 70/30 -> 70/30 | 25 | unchanged |
  | `legacy.streamco.example` | no policy | - | unmanaged |

### Phase 5: Apply, health gate, observability
- Version check; writes with `If-Match` and a `change_id` per plan, hostname and step; soak, then the health gate; single-write rollback.
- `412` stops the hostname.
- Up to `apply.concurrency` hostnames in parallel, with each hostname's steps strictly in order, and failures isolated per hostname.
- Ctrl-C / SIGTERM: no new steps, last known weights printed, exit 130.
- JSON logs for every write, health decision, retry and rollback; a Prometheus metrics file.

### Phase 6: Finalize & verify
- Full test suite: **130 passed** (about 60 s). The scenario tests were run three times in a row with no flaky failures.
- End-to-end runs against `mock_traffic_api.py` with the provided `shiftctl.yaml` unchanged (3 s soak, concurrency 4, the mock's default 5% random `503`s; only the port changed):

  | Scenario | Result | Expected |
  |---|---|---|
  | `happy` | `plan` exit 0; `apply` exit 0 in 11 s: 4 succeeded, `search` unchanged | ✓ |
  | `degraded` | `apply` exit 2: `video` rolled back at step 1, "health gate failed at step 1 (bravo 8.0% 5xx)", back at 80/20; the other three succeeded | ✓ |
  | `chaos` | `apply` exit 0, all targets reached; the metrics showed 3 `PUT` `504`s and 1 `PUT` `503`, and none became a conflict | ✓ |
  | `list-outage` | `plan` exit 1 after 5 attempts on page 2, "no plan written", no file | ✓ |
  | drift (`/_admin/drift` on `api`) | dry run: `api` `conflict` (version 2 != planned 1, last change by `console:operator`), exit 2 | ✓ |
  | Ctrl-C after the first step | exit 130 within 1 s; summary with last known weights; no new step started | ✓ |
  | `status` host (~40 req/min) | passes with `insufficient_data` warnings | ✓ |

- One gap was found and fixed during this verification (unconfirmed writes on Ctrl-C, see [What the AI got wrong](#what-the-ai-got-wrong)).
- Finished this README: Quick start for a clean machine, the libraries, Before production, Left out, Time spent, and What the AI got wrong.

### Phase 7: Optional extras
- **GitHub Actions CI** (`.github/workflows/ci.yml`), on every push, on pull requests to `main`, and on manual runs:
  - **`lint` job:** `ruff check` on Python 3.13. Errors appear as inline annotations on the changed lines.
  - **`test` job:** a matrix of **Python 3.11, 3.12 and 3.13**. 3.11 is the oldest version `pyproject.toml` promises, and it isn't installed on the development machine, so CI is the only place it is tested. The job installs with `pip install -e '.[dev]'` (the same command as the Quick start), checks that `shiftctl --version` starts, then runs the whole suite, including the real-mock and real-signal tests on Linux.
  - `fail-fast: false`, so one Python version failing doesn't hide the others. A newer push to the same branch cancels the older run. The token is read-only (`permissions: contents: read`). pip downloads are cached.
- **Lint config** in `pyproject.toml`: ruff with `pycodestyle`, `pyflakes`, `isort`, `bugbear` and `pyupgrade` rules, `target-version = "py311"` (so syntax newer than 3.11 is flagged) and a 130-character line limit. The provided `mock_traffic_api.py` is excluded, so it stays untouched. Run it locally with `.venv/bin/ruff check .`.
- **What the first lint run found** (all fixed; the 130 tests still pass): unsorted imports, two long lines, `zip()` without `strict=`, an ambiguous variable name `l`, a `raise` inside `except` without `from`, and one real code smell. In `planner.py`, a helper read the loop variable `i` through a closure. It was correct only because it was called inside the same loop pass, so it's now a plain dict computed per step.
- Resume after a crash and property-based tests were left out (see [Left out](#left-out)).

## Design & decisions

Four decisions were confirmed with the user before implementation:
- samples below `min_requests` pass with a warning;
- rollback is one write;
- retries are capped at 5 attempts with at most 8 s of backoff, under a 4 req/s limit;
- tests use both the real mock and in-process fakes.

The rest were made per phase and are explained below.

- **Validation (`shiftctl/config.py`):** every problem is collected before exiting, so one run shows everything to fix. Each line names the file and hostname, and each issue carries a stable `code` that the tests assert on. Beyond the brief's rules, validation is deliberately strict:
  - duplicate YAML keys are rejected; PyYAML would otherwise silently keep the last one, so `{alpha: 50, alpha: 50}` would become `{alpha: 50}`;
  - `true`/`false` and floats such as `50.0` are not accepted as integer weights (in Python a bool is an int);
  - unknown keys are flagged, which catches typos like `max_steps`;
  - `shiftctl.yaml` itself is validated (types and ranges), and `api.token_env` defaults to `SHIFTCTL_TOKEN` when omitted.
- **Validated policies are normalized:** weights cover every configured CDN, with a missing CDN set to 0, and `max_step` has the default applied. The planner gets one consistent shape.
- **API client (`shiftctl/client.py`):** one `TrafficClient` and one `RateLimiter` are shared by all worker threads.
  - **Rate limit:** a thread-safe token bucket at 4 requests per second with no burst, so parallel hostnames together stay below the mock's 5 req/s.
  - **Retry cap:** at most 5 attempts per request, and `429`s count toward it. On `429`, it waits for `Retry-After` (capped at 60 s). On `5xx`, a timeout or a connection error, it backs off exponentially from 0.5 s with jitter (each delay is 50-100% of `min(8 s, 0.5 s x 2^(attempt-1))`).
  - **No retry** on other `4xx`. Errors are typed: `401` is `AuthError`, `404` is `NotFoundError`, `412` is `ConflictError` (carrying the current record), and anything else is `ApiError`.
  - **Writes are never retried blindly.** After a `5xx` or timeout, the client re-reads the record. If our `change_id` and weights are there, the write landed and its new `ETag` is used. If the record is unchanged at our `ETag`, the `PUT` is sent again. Anything else is a conflict. The `chaos` scenario relies on this. If a signal arrives before that re-read, the client raises `WriteOutcomeUnknown` instead of guessing.
  - **Pagination** follows `next_cursor` until it is null and raises on a failure, so a caller never sees a partial list. A repeated cursor is rejected.
  - **Interruptible waits:** every wait (rate limiter, backoff, `Retry-After`) uses a shared `threading.Event`, so Ctrl-C stops waiting at once.
  - **Token:** read only from the variable named by `token_env`; it never appears in logs or `repr`.
  - **Hooks:** `on_request(method, status)` and `on_retry(reason, method, path, attempt, delay)` feed the logs and metrics without the client knowing about either.

- **Planner (`shiftctl/planner.py`):**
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
    - **Why not just round each step of the straight line?** That was the first design, and it was written in AGENTS.md. Rounding each step **on its own** can round one step down and the next one up for the same CDN, which makes that CDN move `max_step + 1`. Running 200,000 random changes through the rule check found 838 failures (about 0.4%), for example `alpha 68 / bravo 23 / charlie 9 / delta 0` to `alpha 33 / bravo 53 / charlie 0 / delta 14` with `max_step 4`, where alpha moves 5 in step 5. The base-plus-extra approach had 0 failures on the same cases. `compute_steps` still re-checks every rule and raises if one is ever broken, and `tests/test_planner.py` runs 20,000 random changes as a guard (see [What the AI got wrong](#what-the-ai-got-wrong)).
  - **Live state:** a desired hostname missing from the live records stops the plan (exit 1, no file), the same as a validation error. The plan keeps the record's own CDNs, plus any the target turns on. It doesn't add unused `charlie: 0` entries to `api`.
  - **Plan file:** each hostname records `version`, `start`, `steps`, `target`, `max_step`, `owner` and `source` (the file name only). Unchanged hostnames have `steps: []`. Unmanaged records are listed with their weights. There are no timestamps, so the same inputs always produce a byte-identical plan.
  - **Checksum:** SHA-256 over canonical JSON (`sort_keys`, compact separators) of everything except `checksum`. `plan_id` is its first 12 hex characters. The checksum detects edits and corruption, but it is **not** a signature: anyone can recompute it. As a second line of defence, `load_plan` re-checks every step rule, so even a hand-edited plan with a recomputed checksum can't skip `max_step`.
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

- **Apply (`shiftctl/applier.py`, `shiftctl/health.py`):** each hostname goes through:
  1. **Version check:** read the record. If its weights already equal the target, the outcome is `already_applied`. If its `version` differs from the plan, it's `conflict` and nothing is written.
  2. **Write each step** with `If-Match` (the ETag from the read, then from our own last write) and `change_id` `<plan_id>/<hostname>/step-<n>`.
  3. **Soak, then health:** wait `soak_seconds` (an interruptible wait), read health, run the pure gate in `health.py`.
  4. **Rollback on failure:** a single write back to the starting weights with `change_id` `<plan_id>/<hostname>/rollback`, using the ETag from our last successful write.
- **Health gate (`evaluate_health`, a pure function):** a CDN **fails** only when its weight is above 0, it served at least `min_requests` requests, and its 5xx ratio is above `max_error_ratio`. Weight 0 is `no_traffic`. **Fewer than `min_requests` is `insufficient_data`: it passes, with an `insufficient_data` warning log.** Blocking every low-traffic hostname forever (e.g. `status`, about 40 req/min) would make the tool unusable for them, and a tiny sample is noise. The warning keeps it visible. A CDN missing from the health data counts as 0 requests.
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
  - If the signal arrives while an unclear write is being confirmed, the summary says so ("stopped before confirming step n: it may have landed, check the record") instead of printing possibly stale weights as fact.
  - The main thread polls the workers, so it stays free to handle the signal. Tested with real signals sent to a subprocess: it stops in under 8 s, with no step started after the signal.
- **Pre-checks (exit 1, no writes):** invalid config, a plan that fails its checksum or step rules, a missing token, and one read of the first hostname to prove the token works (401). Only then do writes start.
- **Dry run:** the same version check, no writes. It reports `would_apply`, `already_applied` or `conflict` per hostname, with the same exit-code rules.

## Testing

Run everything with `.venv/bin/pytest` (130 tests, about 60 s). The real-mock tests start `mock_traffic_api.py` themselves on free ports, so nothing needs to be running.

Two kinds of tests, as decided up front:
- **Against the real mock** for the brief's scenarios.
- **Against an in-process fake API** for cases the mock can't produce, such as a failed rollback, a vanished record or missing health data, and for exact retry and timeout behaviour.

| Test file | Covers |
|---|---|
| `tests/test_cli.py` | argument parsing for `plan` / `apply`, "highest exit code wins", usage errors exit 1 (never 2), no `--token` flag |
| `tests/test_validation.py` | provided `shiftctl.yaml` and `desired/` load cleanly; `testdata/desired-invalid/` yields exactly the 11 expected issues in one run; hostname rules; bools/floats, duplicate hostnames across files, duplicate YAML keys, YAML syntax errors, empty or missing directory, unknown keys; invalid `shiftctl.yaml` reports every field; `plan` exits 1 and writes no file |
| `tests/test_client.py` | against an in-process fake: token from the environment only, `429` then success, the `5xx` cap (exactly 5 attempts), timeouts, each `4xx` mapped to a typed error with no retry (`401` auth, `404` not found), backoff bounds, Ctrl-C cutting a backoff short, pagination until `null`, a failing page with no partial list, a repeated cursor, `If-Match` and `change_id` on `PUT`, `412` as a conflict, an ambiguous `504` that landed (success), a `503` that didn't land (sent again), a foreign change after a `5xx` (conflict), a signal before a write is confirmed (`WriteOutcomeUnknown`), and the rate limiter across threads. Against the real mock: all 6 records despite 20% `503`s, `list-outage` raising, a bad token, and `chaos` writes with no false conflict |
| `tests/test_planner.py` | the expected steps for api, video, web (3 CDNs), status and the README example; unchanged; missing CDN = 0; ties by CDN name; 20,000 random changes keep every rule with the fewest steps; the seed-data plan matches the table above; determinism; an unknown live hostname gives an issue; a plan file round-trip; an edited plan fails the checksum; a corrupted file; a recomputed checksum still fails the step rules. `plan` CLI against the real mock: exit 0 with a valid file, `list-outage` exits 1 with no file, a missing token exits 1 |
| `tests/test_health.py` | the gate's boundaries: exactly 2% passes, just above fails, exactly `min_requests` counts, fewer passes as `insufficient_data`, weight 0 never fails, one bad CDN fails the step, missing stats |
| `tests/test_observability.py` | JSON log lines with hostname, step and `change_id` context; Prometheus text with HELP/TYPE, labels and cumulative histogram buckets |
| `tests/test_apply_scenarios.py` | **real mock:** happy (exit 0, every target reached with our `change_id`, `search` and `legacy` untouched, metrics file), degraded (video rolled back to 80/20 in one write, the others succeed, exit 2), drift (conflict, the operator's change kept, exit 2), a second apply (`already_applied`, exit 0), chaos (an ambiguous 504 happens, still exit 0 with no conflict), dry run (no writes at all, conflict detected), a tampered plan and a bad token (exit 1, nothing written). **Fake API:** a failed rollback (exit 3, the `HUMAN ACTION REQUIRED` line with last known and starting weights), a vanished record (exit 3), 412 on a step (conflict, no rollback), missing health data (rollback with the step's ETag). **Signals:** SIGINT and SIGTERM to a real subprocess (exit 130 in under 8 s, no new step) |
| `tests/conftest.py` | fixtures: `fake_api` (a scripted in-process HTTP server) and `mock_server(scenario, error_rate)`, which starts `mock_traffic_api.py` on a free port and resets it |

**Determinism:** most real-mock tests use `--error-rate 0`. The happy-path tests keep random `503`s on, to prove the retries work. The chaos test uses `concurrency: 1`, which keeps the mock's seeded random rolls in a fixed order, so an ambiguous `504` always happens.

## Observability

**Logs:** one JSON object per line on **stderr**; stdout carries only the plan and the final summary. Every line has `ts` (UTC), `level` and `event`. Lines written while working on a hostname also carry `hostname`, `step` (a number, or `"rollback"`) and `change_id`. The token is never logged.

| Event | Level | Extra fields |
|---|---|---|
| `apply_started` / `apply_finished` | info | `plan_id`, `dry_run`, `concurrency` / `exit_code` |
| `version_conflict` | warning | `version`, `planned` |
| `step_written` | info | `weights`, `version` |
| `write_conflict` / `write_failed` / `write_unconfirmed` | warning / error / error | `updated_by` / `error` / `detail` |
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

What I would add before letting this change real traffic:

- **Plan authenticity:** sign `plan.json` (an HMAC or a CI signing key), so `apply` checks *who* produced the plan, not only that it's intact. Today the checksum only proves integrity.
- **One run at a time:** `If-Match` already prevents silent overwrites, but two `apply` runs of different plans could still fight over the same hostname, causing conflicts and confusing rollbacks. A lease per hostname, or a CI concurrency group, would prevent that.
- **Crash safety:** if `apply` is killed with SIGKILL, some hostnames are left mid-way. The `change_id`s in `updated_by` show exactly where, but there's no `resume`. A journal of completed steps would let a run continue safely (see Left out).
- **Better health signal:** in production, health data lags by about one TTL.
  - Soak at least 2 × TTL, as `shiftctl.yaml` notes.
  - Take more than one health sample per step, and compare against the CDN's error rate before the change, not a fixed 2%.
  - Gate on latency too, not only 5xx.
  - For low-traffic hostnames, combine several windows, rather than letting `insufficient_data` pass forever.
- **Paging people:** `needs_person` and `rollback_failed` should alert the on-call engineer (pager or chat), not only print a line. Push the metrics to a Pushgateway or the run's CI job, so they're kept.
- **Secrets:** read the token from a secret manager or a CI-injected variable, scoped to the vendor API, and rotate it regularly.
- **Run from CI:** `plan` on every pull request (posting the plan as a comment), with a reviewed approval before `apply`, so desired state, plan and apply are linked in the audit trail.
- **Type checking:** add `mypy --strict` to CI. The code is fully type-annotated and `ruff` runs in CI, but no type checker has been run yet.
- **Tuning:** move the retry cap, rate limit and backoff into `shiftctl.yaml`; honour `Retry-After` in its HTTP-date form; adapt to rate-limit headers if the vendor sends them.
- **Windows:** signal handling was only tested on macOS/Linux.

## Left out

- **Phase 7 extras**, all optional in the brief:
  - **Resume after a crash:** not built. The idea: read each record and use `updated_by == <plan_id>/<host>/step-<n>` together with `version` to find the last completed step, and refuse to continue if anyone else touched it. That would keep conflict detection intact.
  - **Property-based tests:** no Hypothesis. A seeded random test runs 20,000 changes through the step rules instead. Hypothesis would add input shrinking.
- **A rollback after a stop:** if a signal arrives after a step has landed, the hostname stays at that step and the summary says so. It isn't rolled back automatically, because rolling back would be a new write after the operator asked us to stop.
- **Re-checking unchanged hostnames:** `apply` doesn't read hostnames that were `unchanged` at plan time; there is nothing to write.
- **Configurable retry and rate settings** (see Before production).

## Time spent

Estimates per phase. They include reviewing and explaining the code along the way, not only writing it.

| Phase | Time |
|---|---|
| 0 Bootstrap | ~5 min |
| 1 CLI skeleton | ~20 min |
| 2 Validation | ~35 min |
| 3 API client | ~35 min |
| 4 Planner | ~35 min |
| 5 Apply, health, observability | ~70 min |
| 6 Verify & README | ~30 min |
| 7 GitHub Actions CI (optional) | ~15 min |
| **Total** | **~4 h 05 min** (3 h 50 min for the required work) |

## What the AI got wrong

From `NOTES.md`, which was kept as the work went on. Each entry was caught by a test, a check, a linter, or the user's review:

| When | What the AI produced | What was wrong | How it was caught | Fix |
|---|---|---|---|---|
| Planning | A plan that wrote the README only at the end | The user wanted to follow and prepare each phase | The user's review | The README became a living document, created in Phase 0 with every phase's requirements |
| Phase 2 | A test expecting `10 validation error(s)` for `desired-invalid` | Its own expected-issue table adds up to 11 | The first `pytest` run | Test corrected to 11 |
| Phase 2 | A comment pass with only module docstrings and section markers | The user wanted short block comments inside functions | The user: "nothing changed yet" | The AGENTS.md rule was extended and applied to every `.py` file |
| Phase 3 | An estimate that trimming would save 110-140 lines | It saved 57 | Counting lines afterwards | The real number was reported |
| **Phase 4** | **The step algorithm in AGENTS.md: round each interpolated step on its own** | **It moves a CDN by `max_step + 1` in about 0.4% of random changes** | **The AI doubted it while implementing and ran 200,000 random cases before writing tests: 838 failures** | **Bounded base-plus-extra moves (see [Planner](#design--decisions)); 0 failures; a 20,000-case test guards it** |
| Phase 5 | A chaos test with 4 workers that looked for a 504 in the logs | 504s are counted in metrics, not logged, and with parallel workers a 504 happening at all was random | The first test run | `concurrency: 1` (deterministic) and an assertion on the `PUT`/`504` metric |
| Phase 5 | On Ctrl-C during the re-read after an unclear `PUT`, the old weights were printed as "last known" | The write may have landed, so those weights could be wrong | Phase 6 manual Ctrl-C run, then a review of every stop path | `WriteOutcomeUnknown`, an honest summary line, and a test |
| Phase 5 | "apply takes about 30 s" in the Quick start | It takes about 11 s with 4 hostnames in parallel | Timing the Phase 6 runs | Corrected |
| Phase 7 | A helper in `compute_steps` that read the loop variable `i` through a closure | Correct only by accident of when it was called; a later refactor could silently use the wrong step | The first `ruff check` run while adding CI (B023) | A plain dict computed per step |

**Lesson:** the one serious error, the step algorithm, came from a rule that "sounded right" and was even written into the agent's instructions. A cheap randomized check against the invariants found it in seconds. Where tests mattered most, every invariant (sum 100, `max_step`, last step equals target) is checked in code, not only in a few example tests.

## Libraries used

**Third-party:** three packages, each with a minimum version in `pyproject.toml`. Only PyYAML is needed at runtime.

| Library | Used for | Where |
|---|---|---|
| **PyYAML** (`yaml`, runtime) | parsing `shiftctl.yaml` and `desired/*.yaml`, with a `SafeLoader` subclass that rejects duplicate keys | `config.py` |
| **pytest** (development only) | test runner, fixtures (`tmp_path`, `monkeypatch`, `capsys`), parametrized tests | `tests/` |
| **ruff** (development only) | linter, run locally and in CI; configured in `pyproject.toml` | `.github/workflows/ci.yml` |

**Build, install and CI tooling:** `setuptools` (the build backend in `pyproject.toml`), `pip` (installs into the venv), `venv` (the project-local `.venv`), and the GitHub Actions `actions/checkout@v4` and `actions/setup-python@v5`.

**Python standard library:** everything else. HTTP uses `urllib`, not `requests`, to keep the runtime install to one dependency.

| Purpose | Modules | Where |
|---|---|---|
| Command line | `argparse`, `sys` | `cli.py`, `__main__.py` |
| HTTP client | `urllib.request`, `urllib.error`, `urllib.parse` (`quote`, `urlencode`), `http.client` (connection errors), `email.message` (the response-headers type) | `client.py` |
| JSON, hashing, files | `json`, `hashlib` (SHA-256 checksum), `tempfile` + `os.replace` (atomic writes), `os` (environment variables), `pathlib` | `planner.py`, `observability.py`, `client.py`, `config.py` |
| Validation | `re` (hostname regex), `urllib.parse.urlparse` (base URL) | `config.py` |
| Step maths | `math` (`ceil`, `floor`), `fractions.Fraction` (exact interpolation, no float rounding) | `planner.py` |
| Retries | `random` (jitter), `time` (`monotonic`) | `client.py` |
| Concurrency and signals | `threading` (`Event`, `Lock`, `RLock`, thread-local log context), `concurrent.futures` (`ThreadPoolExecutor`, `wait`), `signal` (SIGINT/SIGTERM) | `applier.py`, `cli.py`, `client.py`, `observability.py` |
| Logs and metrics | `datetime` (UTC timestamps), `collections.Counter`, `contextlib.contextmanager` | `observability.py` |
| Data types | `dataclasses`, `enum` (`IntEnum`, `StrEnum`), `typing` (`Any`, `Literal`, `TextIO`), `collections.abc`, `types.FrameType` | throughout |
| Tests only | `http.server` (`ThreadingHTTPServer` for the fake API), `socket` (free ports), `subprocess` (starting the mock and the signal tests), `io`, `random` (seeded random step tests) | `tests/` |

`mock_traffic_api.py` (provided) also uses only the standard library.
