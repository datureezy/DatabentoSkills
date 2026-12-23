# Dataset and symbology checks

Use the dataset, schema, input symbology and UTC window together. The
[checked schema lists](../VERIFIED_AGAINST.md#authenticated-historical-metadata-checks)
are dated observations. Use `metadata.list_schemas(dataset)` for a new request.

## GLBX.MDP3 — parent exposure

This dataset covers CME, CBOT, NYMEX and COMEX. With `--stype-in parent`,
`ES.FUT` can include outright futures and spreads. Ask which contracts the
user intended before treating a parent as a single instrument. The verified
`InstrumentClass` codes are `FUTURE` (`F`) and `FUTURE_SPREAD` (`S`).

For 2025-01-06 UTC, `symbology.resolve()` returned `status=0`, `ES.FUT`
in `symbols`, empty `partial` and `not_found` lists, and 41 child keys in
`result`. Each child had one interval. A lookup of `result["ES.FUT"]` would
miss all of them. Inspect the expanded intervals for a single parent.
Resolve parents separately if the response cannot attribute children to inputs.
The observed count is specific to that request.

## OPRA.PILLAR — trade side and identity

- OPRA trade side is `N`. Keeping only `side == 'B'` discards those trades.
  Keep `N` when counting trades. The field supplies no buy or sell direction
  for those rows. Do not infer one from this filter.
- Preserve the entire 21-character OCC symbol, including spaces. Quote it as
  one shell argument. Avoid trimming or collapsing padding.
- Live and Historical instrument IDs can differ. Match the symbol using the
  applicable mappings on both sides. Absent or ambiguous mappings make the
  comparison `INCONCLUSIVE`.
- The checked schema list included `cmbp-1` and `tcbbo` and omitted `mbp-1`,
  `tbbo` and `mbo`. The published start for `cmbp-1`, `tcbbo` and `cbbo-1s`
  is 2023-03-28. Trades, OHLCV, statistics, definitions and `cbbo-1m` have
  history from 2013-04-01. Earlier history is subsampled.

## EQUS.MINI — schema and sequence

The checked list included `trades` and `definition` and omitted `status` and
`mbo`. For an unsupported pair, show the returned supported schemas and
stop before pricing. Let the user choose the data they need.

Sequences are zero. Count matching records by resolved instrument, event
time, record type, price, size, side and action as applicable. Preserve the
number of occurrences of each record. A set would lose duplicate trades.

## XNAS.ITCH — venue scope

This is Nasdaq’s exchange book. Compare like-for-like venue coverage before
interpreting a count difference. A consolidated market total can include
activity outside Nasdaq. The checked list included `imbalance` and `mbo`.

## UTC boundaries and resolution

For a single UTC day beginning 2025-01-06, use these distinct end values.

| Operation | Start | End | Meaning |
| --- | --- | --- | --- |
| Historical request | `2025-01-06` | `2025-01-07` | Exclusive end, using receive time where available |
| `get_dataset_condition()` | `2025-01-06` | `2025-01-06` | Both calendar dates inclusive |
| `symbology.resolve()` | `2025-01-06` | `2025-01-07` | Exclusive end date |

- `get_dataset_range()` returns `start`, `end` and a `schema` dictionary.
  Check `bounds["schema"][schema]` with an inclusive start and exclusive
  end. Preserve up to nine fractional digits when comparing UTC timestamps.
  GLBX began on 2010-06-06, but its `mbo` bounds began on 2017-05-21.
- Condition rows contain `date`, `condition` and nullable `last_modified_date`.
  Use `date` for coverage. The checked XNAS day returned `available`.
  The other documented conditions are `degraded`, `pending` and `missing`.
- Check `partial`, `not_found` and each requested symbol’s intervals.
  A mixed raw-symbol query returned `status=2` (`Not found`) with a valid
  mapping for one input and an empty list for the unknown input.
  Interval fields `d0`, `d1` and `s` were strings, including the numeric ID in `s`.

## Live replay and symbol counts

Intraday replay normally covers the prior 24 hours and can be shorter during
nonpublishing periods. GLBX MBO and definitions also support replay of the
full weekly session. A subscription added after session start cannot replay.

The [Historical example and Live client checks](../VERIFIED_AGAINST.md#dataset-and-live-constraints)
distinguish 2,000 input symbols per Historical request from Python Live
protocol batches of 500. Neither figure establishes a Live `subscribe()` cap
or a limit on resolved instruments per session.
