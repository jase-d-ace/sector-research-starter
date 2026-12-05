# CLAUDE.md
 
Personal, single-user stock research dashboard for the technology sector. Runs locally. One nightly batch job writes SQLite; FastAPI serves precomputed rows; React reads the API.
 
**Not a product. Not investment advice. Not hosted.**
 
## Read this first, every session
 
1. **`docs/SPEC.md`** — always. It is short and carries the scope and guardrails.
2. **`docs/TASKS.md`** — find the current phase; tasks are ordered and each has a done-criterion.
3. The document that phase names: `docs/DATA_SOURCES.md`, `docs/CONFIG_LAYER.md`, or `docs/API_CONTRACT.md`.
 
Do not read all five documents in full at the start. Read `docs/SPEC.md`, then the phase you are on.
 
## Non-negotiable rules
 
**Missing data is `null`, never `0`.** A missing margin rendered as `0` becomes a 0% margin; a missing denominator becomes infinity. Both look like findings. Nulls propagate and render as an em dash. This is a correctness requirement.
 
**No magic numbers.** Every threshold, window, rate limit, and tolerance comes from `config.toml`. If you are about to type a number into a formula, it belongs in config instead. See `docs/CONFIG_LAYER.md`.
 
**No endpoint triggers an external fetch.** The API reads SQLite only. All external calls happen in the nightly ingest job. `grep` for outbound HTTP in `/api` should find nothing.
 
**Write `raw_responses` from the first ingest task.** Raw payloads make recomputation free when a threshold or formula changes. Without them, every tuning adjustment re-spends an API budget that is already two hours per full price refresh.
 
**Ask rather than guess.** When a decision is not covered by these documents, stop and ask. `docs/TASKS.md` ends with six items that are explicitly open.
 
**Do not build** anything in `docs/SPEC.md` §7: no auth, no Docker, no CI, no migration framework, no ORM, no alerting, no multi-sector support, no caching beyond SQLite, nothing hosted.
 
## The three expensive traps
 
These produce plausible-looking wrong numbers. Full rules in `docs/DATA_SOURCES.md` §4.
 
1. **Select EDGAR facts by period duration, not by form type.** A single 10-Q reports both a 3-month and a year-to-date value for the same tag. Only `end − start` distinguishes them.
2. **Q4 has no 10-Q.** Derive it as `FY − (Q1 + Q2 + Q3)`. **If any quarter of a trailing-4Q window is missing, the result is `null`** — never a three-quarter sum wearing a year's label.
3. **Fiscal years are not aligned.** Apple ends in September, Nvidia in January. Never rank the universe on a single-quarter metric. `period_end` is authoritative; `fiscal_period` is a display label.
 
## Session boundaries
 
The database is the handoff between sessions. Each phase ends with verifiable state on disk, so a fresh session picks up by inspecting SQLite — not by reading history. **Commit at every phase boundary.**
 
| Session | Tasks | Also reads |
|---|---|---|
| 1 | Phase 0 + 1.1–1.2 | `docs/CONFIG_LAYER.md` |
| 2 | 1.3–1.4 | `docs/DATA_SOURCES.md` §2–3 |
| 3 | 2.1 only | `docs/DATA_SOURCES.md` §3.3 |
| 4 | 2.2–2.5 | `docs/DATA_SOURCES.md` §4–6 |
| 5 | Phase 3 | `docs/DATA_SOURCES.md` §7–8 |
| 6 | Phase 4 | `docs/API_CONTRACT.md` |
| 7 | Phase 5 | `docs/API_CONTRACT.md`, `docs/SPEC.md` §4 |
| 8 | Phase 6 | All |
 
Phase 5 may optionally be built early against fixture JSON derived from `docs/API_CONTRACT.md`, before any API exists. If you are that session, you have been told so — do not attempt to call endpoints.
 
## Layout
 
```
/ingest    the nightly job — all real logic
/api       FastAPI read layer — deliberately dumb
/web       React front end
/data      config data, SQLite db, raw payloads
/docs      SPEC, DATA_SOURCES, CONFIG_LAYER, API_CONTRACT, TASKS
```
 
`/ingest` and `/api` share one module for config loading and database access. Do not duplicate either.
 
## Commands
 
```
just ingest    # run the nightly job
just api       # serve the API
just web       # run the front end
```
 
**These do not exist yet.** The `justfile` and a `README.md` with real setup steps are both created by Task 0.1 — treat the three commands above as the interface that task must deliver. Until then there is nothing to run.
 
The toolchain is deliberately unspecified. Task 0.1 requires confirming the Python version and package manager, and the Node package manager, with the user before installing anything.
 
## Key facts worth not re-deriving
 
- **Universe:** ~101 tickers. IGM top ~100 by weight, plus `AMZN` and `TSLA` added manually, plus `IGM` itself as the benchmark. Lives in `data/tickers.csv`.
- **Benchmark is IGM, not XLK.** XLK excludes Alphabet, Meta, Amazon, Netflix, and Tesla, which is most of the sector's large movers by weight.
- **Prices come from Tiingo, not Finnhub.** Finnhub's US candles are paid and it has no adjusted close.
- **Per-ticker news comes from Marketaux only**, already ticker-tagged. **There is no article-to-ticker matcher in this project** — no alias dictionary, no blocklist, no entity resolution. Do not build one.
- **`sentiment_score` is absent from the API contract by design.** Do not add it.
- **Secrets live in `.env`** and are read by the ingest job and API only. No key reaches the browser.
 
