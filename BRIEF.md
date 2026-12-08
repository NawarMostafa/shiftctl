# Take-home assignment: `shiftctl`, safe multi-CDN traffic shifting

## Why this problem matters

Our streaming platform serves web and API traffic for millions of viewers through more than one CDN. Each public hostname resolves through weighted DNS records. For example, 80% of DNS answers point at CDN `alpha` and 20% at CDN `bravo`. We change those weights to roll out a CDN for an endpoint, to prepare for a large live event, or to drain a CDN during an incident.

A weight change reaches viewers within one DNS TTL, typically 60 seconds. A bad change during a live event can move millions of viewers onto a broken path in about a minute. Engineers often set the final weights in one step. Nothing checks the receiving CDN's health, and nothing stops two people editing the same record at once.

Build `shiftctl`, a command-line tool that plans weight changes from files in Git and applies them in small steps, checking health after each one.

## Time and ground rules

- Spend 3 to 4 hours. Stop at 4 hours and list what you would do next in your README.
- Use Go 1.22 or later, or Python 3.11 or later. Choose the language you are strongest in.
- Use any libraries you like, and name them in the README.
- Use AI assistants if you want. We use them daily. In the follow-up interview, you explain and change parts of your code, so make sure you understand all of it.
- Everything runs locally against a provided mock. No cloud account or real CDN is involved.

If time runs short, work in this order: safe `apply` behaviour, then tests, then observability, then polish.

## What you receive

The zip contains these files. Their full contents are listed below.

```text
shiftctl-takehome/
├── BRIEF.md                 # this document
├── mock_traffic_api.py      # mock Traffic API, Python 3.9+, standard library only
├── shiftctl.yaml            # tool configuration
├── desired/                 # desired state, one file per owning team
│   ├── playback.yaml
│   └── web.yaml
└── testdata/
    └── desired-invalid/     # deliberately broken desired state
        ├── bad.yaml
        └── no-owner.yaml
```

### `shiftctl.yaml`

```yaml
api:
  base_url: http://127.0.0.1:8080
  token_env: SHIFTCTL_TOKEN      # name of the environment variable that holds the API token
  timeout_seconds: 5             # per request
cdns: [alpha, bravo, charlie]    # CDNs the tool may route traffic to
defaults:
  max_step: 25                   # largest change to any CDN weight in one step, in percentage points
health:
  max_error_ratio: 0.02          # a CDN fails the health gate above 2% 5xx responses
  min_requests: 500              # below this many requests, the sample is too small to judge
  soak_seconds: 3                # wait after each step before reading health (production uses at least 2x TTL)
apply:
  concurrency: 4                 # hostnames changed in parallel
```

### Desired state

```yaml
# desired/playback.yaml
owner: team-playback
policies:
  - hostname: api.streamco.example
    weights: {alpha: 50, bravo: 50}
  - hostname: video.streamco.example
    weights: {alpha: 20, bravo: 80}
    max_step: 30
```

```yaml
# desired/web.yaml
owner: team-web
policies:
  - hostname: web.streamco.example
    weights: {alpha: 50, bravo: 50}    # charlie is being drained. A missing CDN means weight 0.
    max_step: 10
  - hostname: status.streamco.example
    weights: {alpha: 0, bravo: 100}
    max_step: 50
  - hostname: search.streamco.example
    weights: {alpha: 70, bravo: 30}
```

```yaml
# testdata/desired-invalid/bad.yaml
owner: team-broken
policies:
  - hostname: one.streamco.example
    weights: {alpha: 60, bravo: 30}
  - hostname: img.streamco.example
    weights: {alpha: 50, delta: 50}
  - hostname: img.streamco.example
    weights: {alpha: 100}
  - hostname: Bad_Host..streamco.example
    weights: {alpha: 100}
  - hostname: dl.streamco.example
    weights: {alpha: 0, bravo: 0}
  - hostname: cdn.streamco.example
    weights: {alpha: 110, bravo: -10}
    max_step: 0
  - hostname: tv.streamco.example
    weights: {alpha: 50.5, bravo: 49.5}
```

```yaml
# testdata/desired-invalid/no-owner.yaml
policies:
  - hostname: radio.streamco.example
    weights: {alpha: 100}
```

### Mock Traffic API

Start it with `python3 mock_traffic_api.py --scenario happy`. Set `SHIFTCTL_TOKEN=dev-token`, because the mock accepts only that token.

| Method and path | Purpose | Responses |
|---|---|---|
| `GET /v1/records?cursor=&limit=` | List all records | 200 with `{"items": [...], "next_cursor": "..." or null}`. The server caps `limit` at 2. Treat the cursor as opaque. |
| `GET /v1/records/{hostname}` | Read one record | 200 with an `ETag` header, or 404 |
| `PUT /v1/records/{hostname}` | Replace the weights | Body `{"weights": {...}, "change_id": "..."}` and header `If-Match: <ETag>`. Returns 200 with a new `ETag`, 412 if the record changed (body includes `current`), 422 for invalid weights, 428 without `If-Match`. |
| `GET /v1/health/{hostname}` | Count requests and 5xx responses per CDN over the last 60 seconds | 200 with `{"hostname": "...", "window_seconds": 60, "cdns": {"alpha": {"requests": 150000, "errors_5xx": 150}}}` |

A record looks like this:

```json
{"hostname": "api.streamco.example", "ttl": 60, "weights": {"alpha": 100, "bravo": 0},
 "version": 1, "updated_at": "2026-11-13T10:00:00+00:00", "updated_by": "seed"}
```

These behaviours apply in every scenario:

- Every call needs `Authorization: Bearer <token>`. A missing or wrong token gets 401.
- The mock allows about 5 requests per second across all clients. Above that, it returns 429 with `Retry-After: 1`.
- About 5% of requests return a transient 503 (`--error-rate` changes this). Each request takes 20 to 120 ms.
- The `change_id` you send appears in the record's `updated_by` field.
- Health data reflects a new split immediately. In production it lags by about one TTL, which is why the tool waits after each step.

| `--scenario` | What it simulates |
|---|---|
| `happy` | All CDNs are healthy. |
| `degraded` | CDN `bravo` returns 8% 5xx for `video.streamco.example` once its weight exceeds 40. |
| `list-outage` | Every page of `GET /v1/records` after the first returns 500. |
| `chaos` | 20% of `PUT` requests are applied, then answered with 504 after one second. |

The mock also has test-only admin endpoints, with no auth and no rate limit:

- `POST /_admin/drift` with `{"hostname": "...", "weights": {...}}` simulates an engineer editing a record in the vendor console.
- `GET /_admin/state` returns every record.
- `POST /_admin/reset` restores the initial records.

The full source of `mock_traffic_api.py` is in the zip.

## What to build

### Commands

1. `shiftctl plan --config shiftctl.yaml --desired ./desired --out plan.json` validates the desired state, reads live records and writes a plan. It prints a readable summary and makes no writes.
2. `shiftctl apply --config shiftctl.yaml --plan plan.json [--dry-run]` executes a plan. With `--dry-run`, it checks the plan against live state and prints what it would do, with no writes.

`apply` never computes changes itself. It executes only a plan that a person has reviewed, so reviewers approve exactly what runs.

### Validation

Report every problem in one run, each with its file and hostname. If any check fails, exit 1 and write no plan.

- Each file has a non-empty `owner`.
- Each `hostname` is a valid lowercase DNS name and appears once across all files.
- `weights` uses only CDNs from `cdns`. Each weight is an integer from 0 to 100, and the weights sum to 100.
- `max_step`, if set, is an integer from 1 to 100. Otherwise, the default applies.
- Each desired hostname exists in the live records. The tool never creates or deletes records.

### Planning

- Read every live record by following `next_cursor` until it is null.
- Treat a CDN missing from the desired weights as weight 0.
- If the live weights already match the desired weights, report the hostname as unchanged.
- Report live records that have no desired policy as unmanaged. Never change them.
- Split each change into steps. No step may change any CDN weight by more than `max_step`. Every step has integer weights that sum to 100. Use the fewest steps possible, which is `ceil(largest change / max_step)`.
- For each hostname, record the live `version` the plan started from, the starting weights, the steps and the target.
- Protect the plan file against edits and corruption, for example with a checksum that `apply` verifies.
- Make planning deterministic. The same desired state and live state produce the same steps in the same order.

For example, `api.streamco.example` moves from `alpha 100 / bravo 0` to `50 / 50` with `max_step 25`. The steps are `75/25`, then `50/50`.

### Applying

For each hostname in the plan:

1. Read the record. If its `version` differs from the plan, skip the hostname as a conflict. One exception applies: if the live weights already equal the target, report it as already applied.
2. Write each step with `If-Match`. Send a `change_id` that identifies the plan, the hostname and the step.
3. After each step, wait `soak_seconds`, then read health. A CDN fails the gate when its weight is above 0, it served at least `min_requests` requests, and its error ratio exceeds `max_error_ratio`.
4. If the gate fails, return the hostname to its starting weights and report it as rolled back.
5. If a write returns 412, stop changing that hostname and report it. Never overwrite a change you did not make.

Decide how to handle these cases, and explain your choice in the README:

- A CDN served fewer than `min_requests` requests, so the sample is too small to judge.
- Rollback happens in one write or in reverse steps.
- A rollback write still fails after retries. The tool must make clear that a person needs to act.

Across hostnames:

- Change up to `apply.concurrency` hostnames in parallel. Run the steps for one hostname strictly in order.
- Do not let a failure on one hostname stop the others.
- On Ctrl-C or SIGTERM, start no new steps and stop within a few seconds. Print the last known weights of each hostname.

### Calling the API

- Set a timeout on every request.
- On 429, wait for the `Retry-After` period, then retry.
- On 5xx and timeouts, retry with exponential backoff and jitter. Choose a retry limit and document it.
- Do not retry other 4xx responses.
- Keep the total request rate within the API limit while hostnames run in parallel.
- Read the token from the variable named in `token_env`. Never log it or accept it as a flag.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Every hostname succeeded, was unchanged, or was already applied. |
| 1 | Input was invalid or a pre-check failed. The tool made no writes. |
| 2 | The run finished, but at least one hostname rolled back or was skipped as a conflict. |
| 3 | At least one hostname needs a person, for example after a failed rollback. |
| 130 | A signal interrupted the run. |

If more than one code applies, return the highest.

### Observability

- Write structured JSON logs to stderr. Log each write, health decision, retry and rollback with the hostname, step and `change_id`.
- Keep stdout for the readable plan and the final summary.
- With `--metrics-file <path>`, write Prometheus text format at the end of the run. Include API requests by method and status, retries by reason, step duration and hostname results by outcome. Follow Prometheus naming conventions.

### Out of scope

- Real DNS, real CDNs and cloud accounts
- Creating or deleting records
- A web UI or a long-running service

### Optional extras

These earn credit only after the core works. We do not expect any of them.

- Resume an `apply` that crashed partway, without weakening conflict detection.
- Add a GitHub Actions workflow that runs lint and tests.
- Add property-based tests for the step calculation.

## What to submit

Send a link to a private Git repository, or a zip that includes `.git`. Commit as you work, because we read the history to see how the solution developed. Leave out virtual environments, caches and build output.

1. Source code, plus one command that runs all tests, such as `make test`, `go test ./...` or `pytest`.
2. Unit tests for validation, the step calculation and the health gate.
3. At least one `apply` test against a fake API, either the provided mock or an in-process fake. Cover a rollback and a conflict.
4. A README that explains how to run the tool, your design, your decisions and their reasons, what you would change before production use, what you left out, and roughly how long you spent.
5. A README section titled "What the AI got wrong". If you used AI tools, describe at least two things they produced that you rejected or fixed, and how you noticed. If you did not use AI, describe two bugs you found in your own work and how you found them.

We follow your README on a clean machine and run your tool against each scenario, including cases this brief does not describe.

## How we assess it

We look at five areas, most important first:

1. What your tool does when the API, the health data or other people misbehave
2. How the parts fit together, and how easily they change
3. Whether your tests would catch the bugs that matter
4. Whether an on-call engineer can tell what happened from logs, metrics, exit codes and output
5. Whether your README explains your trade-offs honestly

We prefer a smaller tool that is correct and honest about its gaps over a larger one that is not.

The follow-up interview carries a large part of our decision. You walk us through your design for 10 minutes and explain any part of the code we pick. Then we discuss trade-offs, and you make a change live. You may use your usual tools during the live change, including AI assistants.

If something is unclear, email `<recruiter address>`. We reply within one working day. If you would rather not wait, make a reasonable assumption and record it in your README.
