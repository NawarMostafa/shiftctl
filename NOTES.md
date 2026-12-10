# AI Mistake Log

Running log of AI-produced output that was rejected or corrected. Feeds the README section "What the AI got wrong".

Format: `YYYY-MM-DD | phase | what the AI produced | what was wrong | how it was noticed | fix`

## Entries

- 2026-12-09 | Phase 2 | The AI's CLI test asserted `10 validation error(s)` for `testdata/desired-invalid/` | The expected-issue table it wrote itself adds up to 11 (two out-of-range weights and two non-integer weights for `cdn` and `tv`), so the assertion was wrong, not the validator | The first `pytest` run failed on that line | Corrected the test to 11; the per-issue `Counter` assertion already pinned the exact set
- 2026-12-10 | Phase 4 | The step algorithm the AI wrote into AGENTS.md (and first implemented): linear interpolation per step, each step rounded on its own with largest remainder | Rounding steps independently can move a CDN by `max_step + 1` between two steps (e.g. 68/23/9/0 -> 33/53/0/14 with max_step 4); about 0.4% of random 2-4 CDN changes broke the rule | The AI suspected it while implementing and ran 200,000 random cases through the invariant check before writing tests: 838 failures | Replaced with bounded per-step moves (floor(delta/n) or +1, +1s assigned by largest remainder, forced ones first); 0 failures; a 20,000-case random test now guards it
- 2026-12-10 | Phase 5 | The AI's chaos integration test ran 4 parallel workers and asserted that a 504 appeared in the logs | Ambiguous 504s are counted in metrics, not logged, so the check could never pass; and with parallel workers the order of the mock's seeded random rolls changes, so whether any 504 happens at all was random (~17% chance of none) | The first test run failed on that assertion while the run itself was correct (exit 0, no conflicts) | The test now uses `concurrency: 1` (deterministic mock rolls, always one landed 504) and asserts the `PUT`/`504` metric
