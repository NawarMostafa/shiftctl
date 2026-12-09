# AI Mistake Log

Running log of AI-produced output that was rejected or corrected. Feeds the README section "What the AI got wrong".

Format: `YYYY-MM-DD | phase | what the AI produced | what was wrong | how it was noticed | fix`

## Entries

- 2026-12-09 | Phase 2 | The AI's CLI test asserted `10 validation error(s)` for `testdata/desired-invalid/` | The expected-issue table it wrote itself adds up to 11 (two out-of-range weights and two non-integer weights for `cdn` and `tv`), so the assertion was wrong, not the validator | The first `pytest` run failed on that line | Corrected the test to 11; the per-issue `Counter` assertion already pinned the exact set
