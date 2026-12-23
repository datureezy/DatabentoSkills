---
name: databento-l1-guard
description: Check Databento request costs and symbols before fetching data, investigate Live versus Historical DBN discrepancies, and prepare redacted L2 handoffs.
---

# Databento L1 Guard

## Operating rules

- Before a potentially billable Historical request or a loop of requests,
  run preflight on the intended inputs. A quote never authorizes spending.
- Never retrieve market data, submit a job, start a subscription or send a
  support packet as part of this skill. Use only metadata and local files.
- Read `DATABENTO_API_KEY` from the environment only. Never echo a key,
  request one in chat or put credentials in commands, logs or files.
- Run from the directory containing this file with the [pinned packages](requirements.txt).
  Supply arguments explicitly. No tool needs stdin. Use `--help` for syntax.
- Keep captures and reports outside the repository. Set `case_dir` to a
  private case directory, for example with `case_dir=$(mktemp -d)`.
  Use absolute input paths for existing files. Keep unrelated cases separate.
  Run each step separately and inspect its output before continuing.

## Check dataset assumptions

Read [dataset gotchas](references/dataset_gotchas.md) before changing a
symbol, filtering trades, comparing venues or choosing a schema.

- `GLBX.MDP3` parent `ES.FUT` can include outrights (`F`) and spreads (`S`).
  Explain that exposure. A successful lookup can return only child keys.
- `OPRA.PILLAR` trades carry side `N`. A `side == 'B'` filter drops them.
  Preserve all 21 OCC characters and reconcile IDs through dated mappings.
- `EQUS.MINI` has zero sequences. Preserve duplicate counts. Check schema
  support first, especially for `status` and `mbo`.
- `XNAS.ITCH` covers Nasdaq. Confirm the venue scope of any comparison.
- The Historical example uses 2,000 inputs per request. Python Live batches
  500 symbols internally. Do not infer a Live `subscribe()` cap from either.

## Before a Historical pull

Run `preflight.py` before `timeseries.get_range()` or `batch.submit_job()`.
Use the requested dataset, schema, symbols, symbology, time range and cap.
This example checks one UTC day of parent MBO.

```bash
python scripts/preflight.py --dataset GLBX.MDP3 --schema mbo \
  --symbols ES.FUT --stype-in parent --start 2025-01-06 --end 2025-01-07 \
  --max-usd 5.00 --json > "$case_dir/preflight.json"
```

- Supply `--symbols` as separate arguments or comma-separated values.
  `--stype-in` defaults to `raw_symbol`. Quote symbols containing spaces.
- Use ISO dates or timestamps. UTC is the default and `--end` is exclusive.
  Check the schema’s own bounds. Condition dates include the last day,
  while resolution ends on the following date.
- `--max-usd` defaults to 5.00 inclusive per request. Never treat a
  per-request cap as approval for a loop. Report the scope of the estimate.
- Only add `--quote-definition` when a separate one-day estimate is wanted
  for a parent. This does not download definitions.

Read `status`, `reason` and any warnings. `CLEAR` means the quote is within
the cap. Report it and stop. For `BLOCKED`, address the first failure.

- Unsupported schema → list the supported schemas returned for that dataset.
- Invalid range, coverage or symbols → give the valid bounds, affected dates
  or unresolved inputs and symbology. Avoid unrelated cost advice.
- A degraded-coverage warning can accompany a quote. It cannot establish
  Historical finality for a parity check.
- Spend cap exceeded → report the quote and cap. Only relay lower-tier
  estimates, narrowing or batch guidance when the tool supplies them.
  Never promise savings or raise the cap automatically.

## When Live and Historical differ

For missing rows, sequence gaps or suspected loss, get both local MBO or
trade DBN files. Consult [SDK and wire facts](references/sdk_and_wire_facts.md)
for timestamps, prices, gateway signals, flags and the dwell rule.
Use `--condition available` only after confirming the entire Historical
window is finalized. Otherwise use the known `degraded`, `pending` or
`missing` condition, or `unknown` (the default).

```bash
python scripts/triage_parity.py --live "$case_dir/live.dbn" \
  --historical "$case_dir/historical.dbn" --condition unknown \
  --json > "$case_dir/triage.json"
```

Read `verdict` and `reason` even on a successful exit. Explain the evidence.
Check Live gateway messages first. Skipped records or expired replay take
priority over a later slow-reader warning. Missing `ts_out` disables dwell.
Compare the shared `ts_event` window and account for `ts_recv` boundaries.
Never infer loss from row counts or sequence gaps alone.

| Verdict | Action |
| --- | --- |
| `NO_ISSUE` | Explain parity in the overlap. A wider file alone is harmless. Stop at L1. |
| `L1_LOCAL_ISSUE` | Address reader lag, replay, dwell or filtering of snapshots, mappings and boundaries. Repeat triage after correction. |
| `INCONCLUSIVE` | Check condition, service status, mappings, subscription timing and overlap. If unresolved, suggest an ordinary support question with sanitized timestamps and manual context. |
| `L2_ESCALATE` | Identify the clean Historical record missing inside verified Live coverage. Check the packet gate below. |

## Prepare a local L2 brief

Run `escalate.py` only for genuine `L2_ESCALATE` JSON. A known blocked,
invalid or conflicting preflight stops the handoff. Never bypass a refusal,
edit a verdict or use a clear preflight alone. There is no override.

```bash
python scripts/escalate.py --triage "$case_dir/triage.json" \
  --preflight "$case_dir/preflight.json" --json
```

- Attach the matching `CLEAR` report when present. Omit `--preflight` only
  if there is no preflight for this case.
- Pass reproduction text through `--command TEXT` and a local UTF-8 log
  through `--log-file PATH` so both go through redaction. The command is
  never executed. Keep the generated brief intact. Give any additional
  explanation separately and leave private filesystem paths out of the brief.
- `--include-env` opts into `LANG` and `TZ` when set. Leave it off by default.
- Omit `--json` for Markdown. On refusal, report the reason and stop.
  Review redaction of `db-` keys and Basic authorization headers and check
  for other sensitive content before showing the local draft. Send nothing.
