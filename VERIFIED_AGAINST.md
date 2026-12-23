# Databento verification record

Checked **2026-12-23 UTC** with CPython 3.14.9, `databento==0.94.0`, `databento-dbn==0.79.0`, and `pytest==9.2.0`. The [dependency pins](requirements.txt) match the installed distributions.

**Scope.** Four local SDK checks used synthetic records. Authenticated Historical checks covered schema lists, date ranges, daily conditions, symbol resolution and cost estimates. No market data was downloaded or streamed.

## DBN v3 round-trip

The Python bindings encode `ts_out` directly. Set `ts_out=True` in `databento_dbn.Metadata`, supply a nanosecond `ts_out` to **every** record constructor, and write `metadata.encode()` followed by `bytes(record)` for each record. Reopen with `databento.DBNStore.from_file(path)`.

| Record | Count | Bytes each without → with `ts_out` | Fields observed after decoding |
| --- | ---: | ---: | --- |
| `MBOMsg` | 3 | 56 → 64 | `ts_recv`, `sequence`, `channel_id` |
| `TradeMsg` | 3 | 48 → 56 | `ts_recv`, `sequence`, no `channel_id` |
| `SystemMsg` | 1 | 320 → 328 | `code`, no `ts_recv` |
| `ErrorMsg` | 2 | 320 → 328 | `code`, no `ts_recv` |

Both uncompressed files had 128 bytes of metadata. The files measured 1,400 and 1,472 bytes. Each record grew by eight bytes, with the length field updated. All nine timestamps matched the inputs. The six receive-to-send intervals were `1000, 1250, 980, 50000000, 1020, 1170` ns. The 50 ms spike was deliberately injected.

**Missing timestamp trap.** The control records still had a `ts_out` attribute. Its value was `databento_dbn.UNDEF_TIMESTAMP` (18446744073709551615). Compute dwell only when `store.metadata.ts_out` is true, `record.ts_out != databento_dbn.UNDEF_TIMESTAMP`, and the record has a valid `ts_recv`. The [Live field definitions](https://databento.com/docs/api-live/basics.md) identify `ts_out` as gateway send time.

For MBO and trades, `to_df(map_symbols=False)` indexed on `ts_recv` in UTC and retained `ts_event` as a column. Default prices were `float64`. With `price_type="fixed"`, prices were `int64`. The binding exposes `FIXED_PRICE_SCALE=1000000000` and `UNDEF_PRICE=9223372036854775807`. Check the sentinel before scaling. [Historical request bounds](https://databento.com/docs/api-historical/timeseries.md) use receive time where available and event time otherwise.

## Gateway codes and flags

The pinned bindings expose the following names and values. The final column applies only to `ErrorCode` and follows the [Live gateway error table](https://databento.com/docs/api-live/basics.md#errors).

| Value | `databento_dbn.SystemCode` | `databento_dbn.ErrorCode` | Fatal error |
| ---: | --- | --- | --- |
| 0 | `HEARTBEAT` | — | — |
| 1 | `SUBSCRIPTION_ACK` | `AUTH_FAILED` | Yes |
| 2 | `SLOW_READER_WARNING` | `API_KEY_DEACTIVATED` | Yes |
| 3 | `REPLAY_COMPLETED` | `CONNECTION_LIMIT_EXCEEDED` | Yes |
| 4 | `END_OF_INTERVAL` | `SYMBOL_RESOLUTION_FAILED` | No |
| 5 | `UNSUBSCRIBE_ACK` | `INVALID_SUBSCRIPTION` | Yes |
| 6 | — | `INTERNAL_ERROR` | Yes |
| 7 | — | `SKIPPED_RECORDS_AFTER_SLOW_READING` | No |
| 8 | — | `REPLAY_DATA_AGED_OUT` | Yes |
| 255 | `UNSET` | `UNSET` | — |

A slow-reader warning signals lag. Error 7 confirms skipped records even though the session continues. Error 8 ends the session. The synthetic files round-tripped all three codes.

In synthetic CLI checks, `triage_parity.py` reported `L1_LOCAL_ISSUE` for all three Live signals. Errors 7 and 8 each took priority over a later warning. The local dwell rule flagged the 50 ms maximum with six samples but left five unflagged. A wider Historical file alone gave `NO_ISSUE`, an instrument absent from Live gave `INCONCLUSIVE`, and an interior omission in otherwise matching, finalized fixtures gave `L2_ESCALATE`.

`databento.RecordFlags` values are `F_LAST=128`, `F_TOB=64`, `F_SNAPSHOT=32`, `F_MBP=16`, `F_BAD_TS_RECV=8`, `F_MAYBE_BAD_BOOK=4`, and `F_PUBLISHER_SPECIFIC=2`. Test individual bits with a mask such as `record.flags & databento.RecordFlags.F_SNAPSHOT`.

## Authenticated Historical metadata checks

`metadata.list_schemas()` returned the following results on 2026-12-23. Check the current response for each request because availability can change.

| Dataset | Schema count | `status` | `mbo` | Selected observations |
| --- | ---: | --- | --- | --- |
| `GLBX.MDP3` | 17 | Yes | Yes | Both `mbp-1` and `cmbp-1` were listed. |
| `OPRA.PILLAR` | 12 | Yes | No | `cmbp-1` and `tcbbo` were listed. `mbp-1` and `tbbo` were absent. |
| `EQUS.MINI` | 10 | No | No | `trades` and `definition` were listed. |
| `XNAS.ITCH` | 15 | Yes | Yes | The list included `imbalance`. |

Two `XNAS.ITCH` requests covered the same UTC day, 2025-01-06.

- `get_dataset_condition()` with both dates set to January 6 returned a one-element list. Its dictionary contained `date`, `condition` (`available`), and a string `last_modified_date`.
- `symbology.resolve()` with January 6 through January 7 exclusive returned a dictionary for one valid and one unknown raw symbol. The overall `status` was **2** (`Not found`). The valid symbol still had a mapping with a **string** instrument ID in `s`. The unknown symbol appeared in `not_found` and had an empty interval list under `result`. The `partial` list was empty.

Inspect each symbol’s intervals and the unresolved lists. A nonempty `result` can include an unresolved symbol, and status 2 can coexist with a valid mapping.

Two further observations came from a `GLBX.MDP3` check for 2025-01-06 UTC.

- `metadata.get_dataset_range()` returned a dictionary with `start`, `end` and `schema`. UTC strings had nanosecond precision. The dataset began at `2010-06-06T00:00:00.000000000Z`, while `schema["mbo"]["start"]` was `2017-05-21T00:00:00.000000000Z`. Each schema has its own bounds.
- `symbology.resolve()` with one parent, `ES.FUT`, returned `status=0` and empty `partial` and `not_found` lists. `symbols` contained `ES.FUT`. The 41 child keys in `result` each had one interval with a string instrument ID. There was no literal `ES.FUT` result key.

## Documented bounds and response fields

Offline SDK checks confirmed that Python dates and ISO strings serialize identically. The authenticated checks used ISO strings. The table includes documented statuses beyond those observed above.

| Method | Contract to check |
| --- | --- |
| [Dataset range](https://databento.com/docs/api-historical/metadata/metadata-get-dataset-range.md) | Check the requested schema’s range under `schema`. Include `start` and exclude `end`. |
| [Dataset condition](https://databento.com/docs/api-historical/metadata/metadata-get-dataset-condition.md) | Both UTC dates are inclusive. Each row has `date`, `condition`, and nullable `last_modified_date`. Conditions are `available`, `degraded`, `pending`, or `missing`. |
| [Symbol resolution](https://databento.com/docs/api-historical/symbology.md) | Include `start_date` and exclude `end_date`. The response includes `result` intervals (`d0`, `d1`, `s`), `symbols`, `stype_in`, `stype_out`, both dates, `partial`, `not_found`, `message`, and integer `status`. Codes 0, 1, and 2 mean OK, partially resolved, and not found. |

The [authentication guide](https://databento.com/docs/api-historical/basics.md#authentication) specifies a 32-character key starting with `db-`. One credential matched that format in memory. A single observation cannot establish the full suffix alphabet.

## Dataset and Live constraints

| Dataset | Documented behavior |
| --- | --- |
| [GLBX.MDP3](https://databento.com/docs/datasets/glbx-mdp3.md) | CME, CBOT, NYMEX, and COMEX. [Parent symbology](https://databento.com/docs/conventions/symbology.md#parent) includes outrights and spreads for `ES.FUT`. The SDK maps `FUTURE` to `F` and `FUTURE_SPREAD` to `S`. |
| [OPRA.PILLAR](https://databento.com/docs/datasets/opra-pillar.md) | Trade side is `N`. Preserve all 21 characters of the OCC symbol. Live and Historical instrument mappings can differ. Resolve identities before comparing records. |
| [EQUS.MINI](https://databento.com/docs/datasets/equs-mini.md) | Sequence values are zero. A sequence alone cannot identify a record. |
| [XNAS.ITCH](https://databento.com/docs/datasets/xnas-itch) | Nasdaq’s exchange book covers that venue. Avoid treating its counts as a consolidated market total. |

[OPRA history](https://databento.com/blog/opra-improvements-coming-soon) starts on 2013-04-01 for trades, OHLCV, statistics, definitions, and `cbbo-1m`. The published start for `cmbp-1`, `tcbbo`, and `cbbo-1s` is 2023-03-28. Earlier data is subsampled.

[Intraday replay](https://databento.com/docs/api-live/basics.md#intraday-replay) normally covers the prior 24 hours, sometimes less during nonpublishing periods. GLBX MBO and definitions also support replay of the full weekly session. New subscriptions added after session start cannot replay.

The [Historical request example](https://databento.com/docs/examples/basics-historical/requesting?lang=python) describes 2,000 input symbols per request. The installed Python Live client splits symbol lists into batches of 500 in `databento.live.protocol`. These observations do not establish a cap on a Python Live `subscribe()` call or on resolved instruments per session.
