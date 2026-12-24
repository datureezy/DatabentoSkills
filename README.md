# Databento L1 Guard

## What stays at L1

A coding agent can request unintended spreads or mistake a row-count difference for lost trades.
This [Agent Skill](SKILL.md) checks requests and compares local captures before those mistakes become L1 tickets.
It drafts a redacted L2 brief only when a healthy Live capture lacks a clean, finalized Historical event inside the overlap.

## Ticket-Deflection Matrix

| Customer question | First check |
| --- | --- |
| Can I get MBO for $5? | [Preflight](scripts/preflight.py) quotes MBO and prices alternatives if it exceeds the cap. |
| Why did I get spreads? | The [`ES.FUT` parent](references/dataset_gotchas.md) includes outright futures (`F`) and spreads (`S`). |
| Where did my OPRA trades go? | [OPRA.PILLAR](references/dataset_gotchas.md) reports side `N`. Filtering for `B` drops those trades. |
| Why did `EQUS.MINI` reject `status`? | [Preflight](scripts/preflight.py) lists supported schemas and stops before pricing. |
| Did Live miss a trade? | [Triage](scripts/triage_parity.py) checks gateway signals and matches events in the shared window. |

## Sample output

**Real preflight · free metadata only**

Estimates for one account on 2026-12-23 UTC. The end date is exclusive. No market data was retrieved.

```bash
python scripts/preflight.py --dataset GLBX.MDP3 --schema mbo \
  --symbols ES.FUT --stype-in parent --start 2025-01-06 --end 2025-01-11
```

```text
BLOCKED: Estimated cost $6.510056 exceeds cap $5.000000.
Warning: Parent symbols can include spreads. Instrument class S is FUTURE_SPREAD and F is FUTURE (outright).
Alternative bbo-1m: $0.032173
Alternative bbo-1s: $0.883353
Alternative mbp-1: $5.011124
Tip: Narrow the symbols to a specific contract, or use ES.c.0 with --stype-in continuous where appropriate.
Tip: For bulk work, use batch.submit_job() instead of looping over timeseries.get_range().
```

Only **`bbo-1m` and `bbo-1s`** fit the default **$5 cap**.

**Generated from synthetic test fixtures — no exchange data redistributed**

In a separate case, [`triage_parity.py`](scripts/triage_parity.py) identified one trade deliberately omitted from Live.

```text
L2_ESCALATE — Live lacks 1 clean Historical record inside the overlap.
GLBX.MDP3  Historical available
Example  instrument=101  ts_event=1736121600300000000  sequence=56
Live dwell (ns)  n=6  p50=1000  p95=1000  max=1000
```

[`escalate.py`](scripts/escalate.py) used the triage JSON to draft this brief locally. Nothing was sent.

<details>
<summary>View the L2 brief with the redacted log</summary>

```text
# L2 incident brief

## Environment and SDK versions

    python=3.14.9  os=Darwin  databento=0.94.0  databento-dbn=0.79.0

## Metadata snapshot

    GLBX.MDP3  Historical available
    Event overlap (ns)  1736121600000000000 to 1736121600600000000
    Live dwell (ns)  {"samples": 6, "p50": 1000, "p95": 1000, "max": 1000, "spike": false}

## Triage verdict

    L2_ESCALATE — Live lacks 1 clean Historical record inside the overlap.
    Example  TradeMsg  instrument=101  ts_event=1736121600300000000  sequence=56

## Redacted reproduction command

    python scripts/triage_parity.py --live live.dbn --historical historical.dbn --condition available

## Redacted log

    Authorization: Basic [REDACTED]
```

</details>

## Sample customer reply

**Why does my Live capture have fewer rows than Historical?**

> Are the extra Historical rows near the start or end of your capture? For trades and MBO, `to_df()` indexes rows by receive time (`ts_recv`). A trade can happen just before your cutoff and arrive just after it. Try comparing the same symbols over the shared event-time window (`ts_event`).
>
> Count snapshots and symbol mappings separately from trades and book updates. In your Live log, `SLOW_READER_WARNING` means the reader fell behind. Error 7 (`SKIPPED_RECORDS_AFTER_SLOW_READING`) confirms records were skipped.
>
> Still seeing a gap? Could you share the dataset, symbol, UTC window and one missing timestamp? I’ll check whether Historical is final and look at the Live events on either side.

## Quickstart

From the project root on macOS or Linux, run the tests without an API key.

```bash
venv=$(mktemp -d)
python3 -m venv "$venv"
. "$venv/bin/activate"
pip install -r requirements.txt && pytest
```

On macOS with [CPython 3.14.9](VERIFIED_AGAINST.md), installation and tests took **20.07 s**.
With networking disabled after installation, **104 tests passed in 1.10 s**.
Only the real preflight example needs `DATABENTO_API_KEY` in the environment.
