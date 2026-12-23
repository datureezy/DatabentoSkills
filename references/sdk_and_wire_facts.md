# SDK and DBN field guide

Use this guide when a price, timestamp or row count looks wrong. The
[verification record](../VERIFIED_AGAINST.md) covers DBN v3 with
`databento==0.94.0` and `databento-dbn==0.79.0`. The triage rules below
describe the local tool. They are separate from gateway error codes.

## Prices and time in a DataFrame

For MBO and trades, `store.to_df(map_symbols=False)` produced a `ts_recv`
index of type `datetime64[ns, UTC]` and kept `ts_event` as a column.
Historical request bounds use receive time where present, then event time
when receive time is unavailable. A filter on the index can select different
edge rows from a filter on event time.

| Representation | Observed price | How to handle it |
| --- | ---: | --- |
| Default `float64` | `123.5` | Already scaled. Use directly. |
| `price_type="fixed"`, `int64` | `123500000000` | Preserve integers for exact comparisons. Mask undefined values before dividing. |

For a raw fixed-point field, check `UNDEF_PRICE` (`9223372036854775807`)
first. Scaling the sentinel creates a plausible numeric value for a missing price.

```python
import databento_dbn as dbn

def display_price(raw):
    if raw == dbn.UNDEF_PRICE:
        return None
    return raw / dbn.FIXED_PRICE_SCALE  # 1_000_000_000
```

## Read the record type first

- `MBOMsg` has `ts_recv`, `sequence` and `channel_id`. Compare sequences within a channel.
- `TradeMsg` has `ts_recv` and `sequence`. It has no `channel_id`.
- `SystemMsg` and `ErrorMsg` carry gateway codes and lack `ts_recv`.
- `SymbolMappingMsg` associates an instrument with a symbol over an interval.
  Use it to resolve identity and exclude it from market event counts.

`databento.RecordFlags` is a bit mask. For example, test
`record.flags & databento.RecordFlags.F_SNAPSHOT` even when other bits are set.

| Flag | Value | Comparison rule |
| --- | ---: | --- |
| `F_SNAPSHOT` | 32 | Count snapshots separately from incremental events. |
| `F_BAD_TS_RECV` | 8 | An unreliable receive time cannot establish a clean omission. |
| `F_MAYBE_BAD_BOOK` | 4 | Treat book quality as uncertain. |

Other verified bits are `F_LAST=128`, `F_TOB=64`, `F_MBP=16` and
`F_PUBLISHER_SPECIFIC=2`. See the [full gateway code table](../VERIFIED_AGAINST.md#gateway-codes-and-flags)
for errors outside the three reader and replay signals.

## Gateway evidence comes first

Match the message class and enum name together. For example, system code 2
and error code 2 mean slow reading and `API_KEY_DEACTIVATED` respectively.

| Live record | Code | What to tell the user |
| --- | --- | --- |
| `SystemMsg` | `SystemCode.SLOW_READER_WARNING` (2) | The reader lagged. Check how quickly it drains the queue. |
| `ErrorMsg` | `ErrorCode.SKIPPED_RECORDS_AFTER_SLOW_READING` (7) | Records were skipped. The error is nonfatal. Check throughput. |
| `ErrorMsg` | `ErrorCode.REPLAY_DATA_AGED_OUT` (8) | Replay expired and the session ended. Check the requested replay window. |

Each of these signals yields `L1_LOCAL_ISSUE` before dwell or parity analysis.
Either recognized error takes priority over a warning, even if the warning
arrives last. Do not infer skipped records from a warning alone.

## Live dwell

`ts_out` is the gateway send time. On the verified encoder, setting
`ts_out=True` in `Metadata` and supplying `ts_out` on every record added
eight bytes per record. With it disabled, the attribute still existed and
held `UNDEF_TIMESTAMP` (`18446744073709551615`).

Compute `ts_out - ts_recv` in nanoseconds only for usable Live rows when
`store.metadata.ts_out` is true, both timestamps are defined and the send
time is at least the receive time. Missing send times disable this measurement
without deciding parity.

Triage reports nearest-rank p50, p95 and maximum. Its local spike heuristic
requires **all three** conditions. There must be at least six samples, a
maximum of at least 10 ms (10,000,000 ns) and a maximum at least 10 times
p50. A synthetic 50 ms maximum with p50 of 1,020 ns triggered at six samples
and stayed below the sample threshold at five. A spike warrants a reader
and buffering check. It does not prove record loss.

## Interpret the comparison

Compare the shared `ts_event` interval. Preserve duplicate counts and
resolve symbols using the applicable mappings. Check instrument, publisher,
record type and MBO channel before inferring coverage. See the
[dataset rules](dataset_gotchas.md) for OPRA IDs and zero sequences.

| Verdict | Evidence and next step |
| --- | --- |
| `NO_ISSUE` | Comparable records match. Shared sequence gaps or extra rows solely `outside_overlap` are consistent with parity. Stop at L1. |
| `L1_LOCAL_ISSUE` | Check the reported reader or replay signal, dwell spike or differences in snapshot, mapping or time-boundary counts. Correct the relevant issue and repeat. |
| `INCONCLUSIVE` | Finality, overlap, identity, required fields or Live coverage are uncertain. Check subscription timing if a Historical instrument has no Live observations. Obtain better evidence. |
| `L2_ESCALATE` | A healthy Live capture lacks a clean, finalized Historical event strictly between Live observations in the same scope. Retain the original JSON for a local brief. |
