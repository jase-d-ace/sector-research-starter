# Sector Dashboard — Specification

A personal, single-user research dashboard for the technology sector. Runs locally. Not a product.

## 1. Purpose

Answers four questions, refreshed once nightly:

1. Which stocks moved most over the last week, up and down, and against the sector?
2. What is a company's financial condition and trend?
3. What is being reported about it, and what are commentators saying?
4. What has just been filed, and what is about to be reported?

**This is a research tool, not a recommendation engine.** Top movers are a record of past returns. Every screen is a starting point for further research, never a conclusion.

## 2. Universe

**~100 tickers. Custom list, not an index subscription.**

Built as follows:
- Start from the iShares Expanded Tech Sector ETF (IGM) holdings file. IGM tracks the S&P North American Expanded Technology Sector Index and covers technology plus select communication services — so unlike XLK or VGT, it includes Alphabet, Meta, and Netflix.
- Keep the top ~100 by index weight. IGM holds ~296 positions; the tail consists of sub-0.1% weights that will never be notable movers and would quadruple the API budget.
- **Manually add `AMZN` and `TSLA`.** Both are GICS Consumer Discretionary and appear in no technology index.
- Add any other names the user actively watches.

**Why this matters:** GICS splits what people call "tech" across three sectors. Information Technology holds Apple, Microsoft, Nvidia, and Broadcom but not Alphabet, Meta, Amazon, Netflix, or Tesla. A dashboard built on XLK would be missing roughly a third of the sector's large movers by weight.

The universe lives in `data/tickers.csv` and is a data edit, not a code change.

**Benchmark: IGM.** Relative-return calculations use IGM, not XLK — XLK excludes a large share of the universe by weight and would be the wrong yardstick. The benchmark is fetched as one additional ticker.

## 3. Scope

**v1 includes:**
- One nightly batch run
- Two screens: sector main page, per-ticker page
- Price returns, fundamentals, news, filings
- AI summaries of news headlines

**v1 excludes:**
- Intraday or real-time data of any kind
- Multiple refreshes per day
- Analyst ratings, price targets, consensus estimates (paid data)
- Any sector other than technology

## 4. Screens

### 4.1 Main page

Answers "what happened in the sector, and where should I look." Nothing on this page requires study.

| Block | Content |
|---|---|
| Sector header | IGM's own 5-day, MoM, and YoY return |
| Top movers | Best and worst performers over the trailing 5 trading days, with return relative to IGM |
| Breadth | Count of universe names up vs. down vs. flat over the same window |
| Sector news | Two lanes, reporting and opinion (see §4.3) |
| New filings | Any 8-K, 10-Q, or 10-K across the universe since the last run |
| Earnings upcoming | Names reporting in the coming days. Omitted if no free calendar source is resolved |
| Movers with no news | Large moves where no article matched. Often the most interesting research targets |
| Newly tripped flags | Tickers whose automated fundamental checks changed state since the last run |

**Explicitly not on this page:** per-ticker news, fundamentals tables, analyst data, aggregate sentiment scores.

### 4.2 Ticker page

One destination per ticker. All per-ticker content lives here.

**Sticky header, always visible while scrolling or switching tabs:** symbol, name, price, 5-day / MoM / YoY returns, red-flag count.

The sticky header is what makes tabs workable — whichever tab is open, the number that prompted the question stays on screen.

**Two tabs in v1:**

- **Performance** — 5-day, MoM, YoY returns; price chart; return relative to IGM; news sidebar tagged by type (earnings, guidance, analyst action, M&A, legal, other)
- **Fundamentals** — quarterly and annual metric trends, automated red-flag results, and the manual-check list (see `DATA_SOURCES.md` §5–6)

**Post-v1:** an Intraday tab showing delayed quotes refreshed every 15 minutes during market hours. Out of v1 because it is the only screen that cannot be precomputed, and therefore the only exception to the no-fetch-on-request rule.

Every tab displays an "as of" timestamp.

### 4.3 News lanes

All news is presented in two lanes, side by side:

- **Reporting** — established outlets and primary sources
- **Opinion** — contributors, newsletters, commentary

When the lanes disagree, show both. The disagreement is the information.

## 5. Calculations

| Window | Definition |
|---|---|
| **Weekly** | Latest close vs. the close 5 trading sessions earlier |
| **MoM** | Latest month-end close vs. prior month-end. Calendar-anchored |
| **YoY** | Latest month-end close vs. the same month one year earlier. Calendar-anchored |
| **Relative** | Stock return minus IGM return over the same window |

**All return windows use adjusted close** (dividends and splits included).

**Why a rolling 5-day window rather than Friday-to-Friday:** a calendar week is undefined Monday through Thursday — there is no current Friday close — so the main page would show stale data most of the week. A rolling window is well-defined every day and updates nightly.

**Trading days come from the price series itself.** If the price source returned a row for a date, it was a trading day. This removes any need for a market-holiday calendar.

**Movers ranking:** within the universe, filtered by a minimum average volume so thinly traded names do not dominate. Threshold is configurable.

## 6. Guardrails

These are product requirements, not suggestions.

- **Not investment advice.** The dashboard presents data. It does not rank by desirability, score stocks, or suggest actions.
- **Top movers are backward-looking.** Label them as such.
- **News does not always explain a move.** Only associate an article with a move when published within roughly two days of it, and label the association as correlation, not cause. **An empty news panel is a correct answer** — never pad it to imply every move has a driver.
- **Missing data is null, never zero.** A missing value rendered as `0` becomes a 0% margin or an infinite ratio and looks like a finding. Nulls propagate and render as an em dash.
- **Sentiment scores are not rankings.** Neither provider sentiment nor LLM sentiment may drive sort order or headline UI. Both read as more precise than they are.
- **Cross-company comparison on a single quarter is prohibited.** Fiscal years are not aligned (see `DATA_SOURCES.md` §4.3).
- **Private use only.** Several data sources are licensed for internal or non-commercial use.

## 7. Do not build

Agentic tools gold-plate. None of the following is wanted:

- Authentication, user accounts, sessions, or roles
- Docker, containers, or deployment configuration
- CI pipelines or GitHub Actions
- Alerting, email, push notifications
- Multi-sector or multi-user support
- Anything hosted or publicly accessible
- A trading, ordering, or portfolio-tracking feature
- Caching layers beyond the SQLite database
- ORMs beyond what SQLite needs, or a migration framework (see `TASKS.md`)

Single user, one machine, one sector, one nightly run.

## 8. Related documents

| Document | Contents |
|---|---|
| `DATA_SOURCES.md` | Every source, its limits and quirks; EDGAR rules; formulas; thresholds |
| `CONFIG_LAYER.md` | Config file layout, all tunables, loading and run-stamping |
| `API_CONTRACT.md` | Endpoints, response shapes, conventions, error behaviour |
| `TASKS.md` | Ordered build tasks, each with a done-criterion |
