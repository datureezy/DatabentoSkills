"""Compare local MBO and trade captures without assuming contiguous sequences."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
import json
from math import ceil
from pathlib import Path
import warnings

import databento as db
import databento_dbn as dbn
from databento.common.error import BentoWarning


BAD_TIME = dbn.UNDEF_TIMESTAMP
FLAGS = db.RecordFlags
DAY_NS = 86_400_000_000_000
# Different DBN enums can compare equal at the same numeric value.
SIGNALS = {
    (dbn.SystemMsg, dbn.SystemCode.SLOW_READER_WARNING.name): "Drain the Live queue faster.",
    (dbn.ErrorMsg, dbn.ErrorCode.SKIPPED_RECORDS_AFTER_SLOW_READING.name):
        "Records were skipped. Check reader throughput.",
    (dbn.ErrorMsg, dbn.ErrorCode.REPLAY_DATA_AGED_OUT.name): "Replay expired. Check the replay window.",
}


def dwell_summary(samples):
    """Nearest-rank percentiles. The spike threshold is a diagnostic heuristic."""
    n = len(samples)
    if not n:
        return {"samples": 0, "spike": False}
    samples.sort()
    median = samples[ceil(n * .50) - 1]
    return {
        "samples": n, "p50": median, "p95": samples[ceil(n * .95) - 1],
        "max": samples[-1],
        "spike": n >= 6 and samples[-1] >= max(10_000_000, 10 * median),
    }


def midnight(day):
    return (day - date(1970, 1, 1)).days * DAY_NS


@dataclass
class Capture:
    meta: dbn.Metadata
    rows: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    mappings: dict = field(default_factory=lambda: defaultdict(list))
    dwell: list = field(default_factory=list)
    signal: str = ""
    problem: str = ""

    def __post_init__(self):
        for source, intervals in self.meta.mappings.items():
            for interval in intervals:
                target = interval["symbol"]
                if not target:
                    continue
                if self.meta.stype_in == dbn.SType.RAW_SYMBOL and self.meta.stype_out == dbn.SType.INSTRUMENT_ID:
                    instrument, symbol = int(target), source
                elif self.meta.stype_in == dbn.SType.INSTRUMENT_ID and self.meta.stype_out == dbn.SType.RAW_SYMBOL:
                    instrument, symbol = int(source), target
                else:
                    continue  # A parent name cannot identify a single contract.
                self.mappings[instrument].append((
                    midnight(interval["start_date"]), midnight(interval["end_date"]), symbol,
                ))

    def add(self, record, live):
        if isinstance(record, (dbn.SystemMsg, dbn.ErrorMsg)):
            advice = SIGNALS.get((type(record), record.code.name))
            # A warning can precede a confirmed error, but cannot replace it.
            if live and advice and (not self.signal or isinstance(record, dbn.ErrorMsg)):
                self.signal = f"{record.code.name}. {advice}"
            elif isinstance(record, dbn.ErrorMsg):
                self.problem = "A gateway error prevents confirming capture health."
            return
        if isinstance(record, dbn.SymbolMappingMsg):
            self.counts["SymbolMappingMsg"] += 1
            if record.stype_out == dbn.SType.RAW_SYMBOL:
                symbol = record.stype_out_symbol
            elif record.stype_in == dbn.SType.RAW_SYMBOL:
                symbol = record.stype_in_symbol
            else:
                return
            start = 0 if record.start_ts == BAD_TIME else record.start_ts
            self.mappings[record.instrument_id].append((start, record.end_ts, symbol))
            return
        if not isinstance(record, (dbn.MBOMsg, dbn.TradeMsg)):
            self.problem = "Required comparison fields are supported for MBO and trades only."
            return
        if record.flags & FLAGS.F_SNAPSHOT:
            self.counts["F_SNAPSHOT"] += 1
            return
        for flag in (FLAGS.F_BAD_TS_RECV, FLAGS.F_MAYBE_BAD_BOOK):
            if record.flags & flag:
                self.counts[flag.name] += 1
                self.problem = f"{flag.name} prevents confirming a clean comparison."
                return
        if BAD_TIME in (record.ts_event, record.ts_recv) or not record.instrument_id:
            self.problem = "A required timestamp or instrument ID is missing."
            return
        if isinstance(record, dbn.TradeMsg) and record.price == dbn.UNDEF_PRICE:
            self.problem = "A trade lacks its price for comparison."
            return
        if live and self.meta.ts_out and record.ts_out != BAD_TIME and record.ts_out >= record.ts_recv:
            self.dwell.append(record.ts_out - record.ts_recv)
        self.rows.append(record)

    def symbol(self, row):
        # DBN indexes MBO and trades by receive time, including mapping lookups.
        names = {name for start, end, name in self.mappings.get(row.instrument_id, ())
                 if start <= row.ts_recv < end and name}
        if len(names) > 1:
            raise ValueError("Ambiguous symbol mappings in the comparison window.")
        return next(iter(names), None)


def read_capture(path, *, live):
    if not path.is_file():
        raise ValueError("Expected a local DBN file.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", BentoWarning)  # Includes truncated DBN tails.
        store = db.DBNStore.from_file(path)
        capture = Capture(store.metadata)
        for record in store:
            capture.add(record, live)
    return capture


def in_bounds(meta, ts):
    return (meta.start == BAD_TIME or meta.start <= ts) and (meta.end is None or ts < meta.end)


@dataclass(frozen=True)
class Event:
    scope: tuple
    ts_event: int
    sequence: int
    payload: tuple
    # Keep Historical lookup evidence without comparing receive times or remapped IDs.
    ts_recv: int = field(compare=False)
    instrument_id: int = field(compare=False)


def compare_rows(capture, other, first, last):
    counts = Counter()
    instruments = set()
    other_names = {name for intervals in other.mappings.values() for _, _, name in intervals}
    for row in capture.rows:
        symbol = capture.symbol(row)
        if capture.meta.dataset == "OPRA.PILLAR":
            if not symbol:
                raise ValueError("OPRA instrument IDs require unambiguous symbol mappings on both sides.")
        elif symbol and symbol not in other_names and not other.symbol(row):
            # One-sided mapping on a stable-ID feed. Keep the common numeric ID.
            symbol = None
        # Check subscription coverage across the capture, even if all of one
        # instrument's records will be clipped at the overlap boundaries.
        instrument = symbol or row.instrument_id
        instruments.add(instrument)
        if any(in_bounds(meta, row.ts_event) != in_bounds(meta, row.ts_recv)
               for meta in (capture.meta, other.meta)):
            capture.counts["ts_recv_boundary"] += 1
            continue
        if not first <= row.ts_event <= last:
            capture.counts["outside_overlap"] += 1
            continue
        is_order = isinstance(row, dbn.MBOMsg)
        scope = (instrument, row.publisher_id, type(row).__name__,
                 row.channel_id if is_order else None)
        # EQUS.MINI has zero sequences. Payload fields distinguish ties and
        # Counter preserves identical duplicates regardless of arrival order.
        payload = (row.price, row.size, row.action.value, row.side.value,
                   row.order_id if is_order else row.depth)
        counts[Event(scope, row.ts_event, row.sequence, payload, row.ts_recv, row.instrument_id)] += 1
    return counts, instruments


def inside_coverage(seen, missing):
    # A second symbol or channel cannot establish this subscription's coverage.
    windows = {}
    for event in seen:
        ts = event.ts_event
        lo, hi = windows.get(event.scope, (ts, ts))
        windows[event.scope] = (min(lo, ts), max(hi, ts))
    for event in missing:
        lo, hi = windows.get(event.scope, (0, 0))
        if not lo < event.ts_event < hi:
            return False
    return True


def triage(live, historical, condition):
    dwell = dwell_summary(live.dwell)
    result = {
        "dataset": live.meta.dataset, "condition": condition, "dwell_ns": dwell,
        "filters": {"live": live.counts, "historical": historical.counts},
    }

    def finish(verdict, reason):
        return {**result, "verdict": verdict, "reason": reason}

    if live.signal:
        return finish("L1_LOCAL_ISSUE", live.signal)
    if dwell["spike"]:
        return finish("L1_LOCAL_ISSUE", "Live dwell spike. Check reader throughput and buffering.")
    if condition != "available":
        return finish("INCONCLUSIVE", f"Historical condition is {condition}. Verify finality for the full window.")
    if live.meta.dataset != historical.meta.dataset:
        return finish("INCONCLUSIVE", "The captures cover different datasets.")
    if live.meta.schema and historical.meta.schema and live.meta.schema != historical.meta.schema:
        return finish("INCONCLUSIVE", "The captures use different schemas.")
    for capture in (live, historical):
        if capture.problem:
            return finish("INCONCLUSIVE", capture.problem)
        if capture.meta.partial or capture.meta.not_found:
            return finish("INCONCLUSIVE", "Incomplete symbol coverage in DBN metadata.")
    if not historical.rows:
        return finish("INCONCLUSIVE", "No comparable Historical records for a ts_event overlap.")
    if not live.rows:
        return finish("INCONCLUSIVE", "No Live observations. Check the subscription and its start time.")

    first = max(min(r.ts_event for r in c.rows) for c in (live, historical))
    last = min(max(r.ts_event for r in c.rows) for c in (live, historical))
    if first > last:
        return finish("INCONCLUSIVE", "No ts_event overlap between captures.")
    result["overlap_ns"] = [first, last]
    try:
        seen, live_instruments = compare_rows(live, historical, first, last)
        expected, historical_instruments = compare_rows(historical, live, first, last)
    except ValueError as exc:
        return finish("INCONCLUSIVE", str(exc))
    unseen = historical_instruments - live_instruments
    if unseen:
        example = min(unseen, key=str)
        return finish("INCONCLUSIVE", (
            f"No Live observations for Historical instrument {example}. "
            "Check whether the subscription included it and started in time."
        ))
    if not seen or not expected:
        return finish("INCONCLUSIVE", "No comparable records remain inside the overlap.")
    if seen - expected:
        return finish("INCONCLUSIVE", "Unmatched Live records. Verify symbols, fields and subscription scope.")
    missing = expected - seen
    if missing:
        if not inside_coverage(seen, missing):
            return finish("INCONCLUSIVE", "Check subscription coverage and capture edges for the unmatched records.")
        event = next(iter(missing))
        instrument, publisher, kind, channel = event.scope
        result["missing"] = missing.total()
        result["example"] = {
            "instrument": instrument, "historical_id": event.instrument_id, "publisher_id": publisher,
            "type": kind, "channel_id": channel, "ts_event": event.ts_event,
            "ts_recv": event.ts_recv, "sequence": event.sequence,
        }
        noun = "record" if missing.total() == 1 else "records"
        return finish("L2_ESCALATE", f"Live lacks {missing.total()} clean Historical {noun} inside the overlap.")
    # Different capture lengths are informative even when parity is clean.
    filters = (live.counts.keys() | historical.counts.keys()) - {"outside_overlap"}
    if any(live.counts[name] != historical.counts[name] for name in filters):
        return finish("L1_LOCAL_ISSUE", "Parity after filtering. Exclude mappings and snapshots and align ts_event with ts_recv boundaries.")
    return finish("NO_ISSUE", "Comparable records match within the ts_event overlap.")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Compare Live and Historical MBO or trade DBN files offline.",
        epilog="A dwell spike requires at least 6 samples with a maximum of at least 10 ms and 10 times p50.",
    )
    parser.add_argument("--live", required=True, type=Path, help="Live DBN capture")
    parser.add_argument("--historical", required=True, type=Path, help="Historical DBN slice")
    parser.add_argument("--condition", choices=("available", "degraded", "pending", "missing", "unknown"),
                        default="unknown", help="Use available only for a verified, finalized window.")
    parser.add_argument("--json", action="store_true", help="Emit JSON for escalate.py")
    args = parser.parse_args(argv)
    try:
        result = triage(read_capture(args.live, live=True), read_capture(args.historical, live=False),
                        args.condition)
    except (ValueError, OSError, OverflowError, db.BentoError, dbn.DBNError, BentoWarning):
        result = {"verdict": "INCONCLUSIVE", "reason": "Check both DBN files for missing or corrupt records."}
        print(json.dumps(result) if args.json else f"INCONCLUSIVE — {result['reason']}")
        return 2
    if args.json:
        print(json.dumps(result))
    else:
        print(f"{result['verdict']} — {result['reason']}")
        print(f"{result['dataset']}  Historical {args.condition}")
        if "example" in result:
            example = result["example"]
            print(f"Example  instrument={example['instrument']}  ts_event={example['ts_event']}  sequence={example['sequence']}")
        dwell = result["dwell_ns"]
        if dwell["samples"]:
            print(f"Live dwell (ns)  n={dwell['samples']}  p50={dwell['p50']}  p95={dwell['p95']}  max={dwell['max']}")
        else:
            print("Live dwell unavailable (no usable ts_out).")
        for side, counts in result["filters"].items():
            if counts:
                print(side, " ".join(f"{name}={count}" for name, count in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
