# Store Operations Agent

A Python CLI for the [Express Analytics mock store](https://github.com/ExpressAnalytics/store-ops-starter-kit). It investigates revenue changes, proposes fixes and verifies each approved update.

**Revenue fell 18.81% while page views fell 1.52%.** Conversion dropped from 6.17% to 5.11%. The largest losses followed a price increase on SKU-001 and a hidden listing on SKU-014.

## Quick start

From the repository root, use Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --locked --extra dev --python 3.12
uv run --no-sync python run_trace.py --mode demo
```

Each demo uses a fresh in-memory store. No API key or separate server is required. Type `yes` to approve a proposal or press Enter to decline. Demo changes disappear on exit.

### Optional Gemini ranking

If `.env` is absent, copy `.env.example` to `.env`. Set `GOOGLE_API_KEY` there and keep it private.

```bash
uv run --no-sync --env-file .env python run_trace.py --mode demo --llm
```

Gemini ranks finding summaries according to the manager's priorities. Python accepts only a JSON object whose `order` list includes every finding ID exactly once. The agent calculates proposed values locally. For custom priorities, try `--llm "Review new restocks first"`.

### Running against the local API

Start `uv run --no-sync store-api` in one terminal. In another, run `uv run --no-sync python run_trace.py --mode preview` for a read-only review at `http://127.0.0.1:8100`. Use `--mode apply` to approve changes on that server.

## Findings and actions

Store averages compare November 1–19 with November 21–30, 2026. Price and visibility comparisons exclude the day of each recorded change.

| Product | Evidence | Proposal |
| --- | --- | --- |
| SKU-001 | CHG-003 raised the price from USD 99 to USD 139 on Nov 20. Conversion fell from 7.68% to 1.66%. | Restore USD 99, a 28.78% reduction. |
| SKU-014 | CHG-004 hid the listing on Nov 22. Views fell to zero with 240 units in stock. | Restore active status. |
| SKU-019 | Out of stock. 781 views and zero orders since Nov 26. | Follow up on RO-002 for 300 units. |
| SKU-008 | 105 units at 34.67 orders/day give 3.03 days of cover. | Order 138 units for seven days of cover, assuming one unit per order. |

## Example run

In this excerpt from a demo with Gemini, the reviewer approved only the visibility change.

```text
DAILY REVENUE CHANGE (USD)
SKU-001        -2,200.21  Price increase
SKU-014        -1,577.91  Listing hidden
SKU-019           -96.16  Out of stock now
Other gains      +822.31
Net change     -3,051.97

SKU-014 | Listing hidden
CHG-004 on 2026-11-22 by catalog_import_v2
status: active -> hidden
Orders/day: 30.05 -> 0.00
Views/day: 365.90 -> 0. Stock now: 240
Status: hidden -> active
Approve this change? [yes/N] yes
Status active
SKU-014 | VERIFIED

Verified: 1 | Declined: 2 | Errors: 0
```

## Design and safeguards

- Pydantic validates API responses. Python computes metrics from 600 daily records and uses decimal arithmetic for price checks.
- The agent checks fresh data before each write attempt. It blocks stale approvals, below-cost prices, price changes over 30%, out-of-stock discounts, duplicate open restocks and orders above supplier limits.
- The agent backs off on HTTP 429. It reads the price back, retries once on a mismatch and reports failure if the price still differs. It polls for visibility changes and verifies restocks against the order list.
- `traces/<run_id>.json` records tool inputs and outputs, latency, decisions, verification and Gemini token usage when available.

## Tests

```bash
uv run --no-sync python -m pytest -q
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
```

The 27 tests run without a Gemini key. They use the mock store's reset and fault controls to check diagnosis, policies, silent failures, delayed updates and competing writes during retries.

## With more time

I would make the comparison dates configurable and add server-side idempotency keys to protect against duplicate submissions after a timeout.