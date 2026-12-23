"""Validate Historical metadata and quote a request without retrieving data."""

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import math
import re
import sys
import warnings

import databento as db
from databento.common.parsing import symbols_list_to_list
from databento_dbn import DBNError, SType


TIERS = (
    ("mbo", "mbp-10", "cmbp-1"),
    ("mbp-1", "bbo-1s", "bbo-1m", "cbbo-1s", "cbbo-1m"),
    ("tbbo", "tcbbo", "trades"),
    ("ohlcv-1s", "ohlcv-1m", "ohlcv-1h", "ohlcv-1d"),
)
# Suppress raw SDK exceptions, which can contain requests and response bodies.
METADATA_ERRORS = (db.BentoError, DBNError, OSError, ValueError, TypeError, KeyError, OverflowError)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DAY_NS = 86_400_000_000_000
TIME_PATTERN = re.compile(
    r"(\d{4}-\d{2}-\d{2})(?:[Tt ](\d{2}:\d{2}:\d{2})"
    r"(?:\.(\d{1,9}))?([Zz]|[+-]\d{2}:?\d{2})?)?"
)


def utc_ns(value):
    """Parse ISO dates/timestamps without rounding sub-microsecond precision."""
    match = TIME_PATTERN.fullmatch(value)
    if not match:
        raise ValueError("Use an ISO date or timestamp with up to nine fractional digits.")
    day, clock, fraction, offset = match.groups()
    offset = "+00:00" if not offset or offset.upper() == "Z" else offset
    if offset != "+00:00":
        digits = offset[1:].replace(":", "")
        if int(digits[:2]) > 23 or int(digits[2:]) > 59:
            raise ValueError("Invalid UTC offset.")
    stamp = datetime.fromisoformat(f"{day}T{clock or '00:00:00'}{offset}")
    delta = stamp.astimezone(timezone.utc) - EPOCH
    return (delta.days * 86400 + delta.seconds) * 10**9 + int((fraction or "").ljust(9, "0"))


def iso_utc(ns):
    seconds, fraction = divmod(ns, 10**9)
    base = (EPOCH + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S")
    return base + (f".{fraction:09d}" if fraction else "") + "Z"


def utc_day(ns):
    return (EPOCH + timedelta(days=ns // DAY_NS)).date()


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default message can echo arbitrary input, including credentials.
        raise ValueError("Invalid or missing arguments. Run --help for required flags.")


def parser():
    result = Parser(description=__doc__, allow_abbrev=False)
    result.add_argument("--dataset", required=True)
    result.add_argument("--schema", required=True)
    result.add_argument("--symbols", nargs="+", required=True, help="Symbols, optionally comma-separated")
    result.add_argument("--start", required=True, help="ISO date or timestamp (UTC by default)")
    result.add_argument("--end", required=True, help="Exclusive ISO date or timestamp")
    result.add_argument("--stype-in", default="raw_symbol", help="Input symbology (default raw_symbol)")
    result.add_argument("--max-usd", type=float, default=5.0, help="Inclusive spend cap (default 5.00)")
    result.add_argument("--quote-definition", action="store_true",
                        help="Quote one UTC day of definitions for a parent request")
    result.add_argument("--json", action="store_true", help="Emit JSON for escalate.py")
    return result


def emit(result, as_json):
    if as_json:
        print(json.dumps(result, allow_nan=False))
    else:
        print(f"{result['status']}: {result['reason']}")
        for warning in result["warnings"]:
            print(f"Warning: {warning}")
        if "definition_usd" in result:
            print(f"Separate one-day definition estimate: ${result['definition_usd']:.6f}")
        for item in result.get("alternatives", []):
            print(f"Alternative {item['schema']}: ${item['cost_usd']:.6f}")
        for tip in result["tips"]:
            print(f"Tip: {tip}")
    return 0 if result["status"] == "CLEAR" else 2


def quote(client, request):
    value = client.metadata.get_cost(**request)
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
        raise ValueError("Invalid cost estimate")
    return float(value)


def add_estimates(client, request, supported, result, definition_day):
    """Extra quotes can fail independently of the established spend decision."""
    if definition_day is not None:
        definition = dict(request, schema="definition", start=definition_day.isoformat(),
                          end=(definition_day + timedelta(days=1)).isoformat())
        try:
            if "definition" not in supported:
                raise ValueError("Definition unavailable")
            result["definition_usd"] = quote(client, definition)
        except METADATA_ERRORS:
            result["warnings"].append("The separate one-day definition estimate is unavailable.")

    if result["status"] == "CLEAR":
        return
    tier = next((i for i, schemas in enumerate(TIERS) if request["schema"] in schemas), None)
    if tier is None:
        return
    result["tips"] = [
        "Narrow the symbols to a specific contract, or use ES.c.0 with --stype-in continuous where appropriate.",
        "For bulk work, use batch.submit_job() instead of looping over timeseries.get_range().",
    ]
    candidates = [s for schemas in TIERS[tier + 1:] for s in schemas if s in supported]
    alternatives = []
    for schema in candidates[:3]:
        try:
            cost = quote(client, dict(request, schema=schema))
        except METADATA_ERRORS:
            result["warnings"].append(f"Could not estimate {schema}.")
        else:
            alternatives.append({"schema": schema, "cost_usd": cost})
    result["alternatives"] = sorted(alternatives, key=lambda item: item["cost_usd"])


def check_bounds(bounds, schema, start, end):
    schema_bounds = bounds["schema"][schema]
    lower, upper = utc_ns(schema_bounds["start"]), utc_ns(schema_bounds["end"])
    if lower >= upper:
        raise ValueError("Invalid range")
    outside = []
    if start < lower or start >= upper:
        outside.append("start")
    if end <= lower or end > upper:
        outside.append("end")
    if outside:
        return (
            f"Requested {' and '.join(outside)} outside valid {schema} UTC bounds "
            f"[{iso_utc(lower)}, {iso_utc(upper)}). Select an available interval."
        )
    return None


def check_conditions(conditions, first_day, last_day):
    if not isinstance(conditions, list):
        raise ValueError("Missing conditions")
    seen, blocked, degraded = set(), [], []
    for row in conditions:
        day = date.fromisoformat(row["date"])
        condition = row["condition"]
        if condition not in {"available", "degraded", "pending", "missing"}:
            raise ValueError("Unknown condition")
        if first_day <= day <= last_day:
            if day in seen:
                raise ValueError("Duplicate conditions")
            seen.add(day)
            if condition in {"pending", "missing"}:
                blocked.append(f"{day} ({condition})")
            elif condition == "degraded":
                degraded.append(str(day))
    for offset in range((last_day - first_day).days + 1):
        day = first_day + timedelta(days=offset)
        if day not in seen:
            blocked.append(f"{day} (no condition)")
    return blocked, degraded


def mappings_by_input(resolution, request):
    """Project a single parent's child intervals without changing the SDK response."""
    if type(resolution["status"]) is not int or resolution["status"] not in {0, 1, 2}:
        raise ValueError("Unknown resolution status")
    mappings = resolution["result"]
    partial, not_found = resolution["partial"], resolution["not_found"]
    if not isinstance(mappings, dict) or not isinstance(partial, list) or not isinstance(not_found, list):
        raise ValueError("Invalid resolution")
    symbols = request["symbols"]
    if request["stype_in"] != "parent" or len(symbols) != 1:
        return mappings

    # Only a single-parent lookup can attribute every returned child to one input.
    # A successful status alone never establishes instrument coverage.
    if resolution["status"] != 0 or partial or not_found:
        return {}
    parent = symbols[0]
    if mappings.get(parent):
        return mappings
    if not all(isinstance(group, list) for group in mappings.values()):
        raise ValueError("Invalid parent intervals")
    return {parent: [interval for group in mappings.values() for interval in group]}


def unresolved_symbols(resolution, request, output_type, first_day, after_day):
    mappings = mappings_by_input(resolution, request)
    unresolved = []
    for symbol in request["symbols"]:
        intervals = mappings.get(symbol, [])
        if not isinstance(intervals, list):
            raise ValueError("Invalid intervals")
        valid = False
        for interval in intervals:
            d0, d1 = date.fromisoformat(interval["d0"]), date.fromisoformat(interval["d1"])
            target = interval["s"]
            if not isinstance(target, str) or not target or d0 >= d1:
                raise ValueError("Invalid mapping")
            if output_type == "instrument_id" and not target.isdigit():
                raise ValueError("Invalid mapping")
            valid |= d0 < after_day and d1 > first_day
        if symbol in resolution["partial"] or symbol in resolution["not_found"] or not valid:
            unresolved.append(symbol)
    return unresolved


def validate_and_quote(args, result):
    request = result["request"]
    start, end = utc_ns(args.start), utc_ns(args.end)
    if start >= end:
        result["reason"] = "Start must be before the exclusive end."
        return
    request.update(start=iso_utc(start), end=iso_utc(end))
    if not math.isfinite(args.max_usd) or args.max_usd < 0:
        result["reason"] = "Use a finite, nonnegative --max-usd value."
        result["max_usd"] = None
        return
    if not request["symbols"] or any(not symbol.strip() for symbol in request["symbols"]):
        result["reason"] = "Supply at least one nonempty symbol."
        return

    stage = "client initialization"
    try:
        client = db.Historical()
        stage = "supported schema lookup"
        supported = client.metadata.list_schemas(dataset=args.dataset)
        if not isinstance(supported, list) or any(not isinstance(s, str) for s in supported):
            raise ValueError("Invalid schemas")
        if args.schema not in supported:
            result["reason"] = (
                f"Unsupported {args.dataset} / {args.schema}. Supported schemas: {', '.join(supported)}."
            )
            return

        stage = "schema range lookup"
        bounds = client.metadata.get_dataset_range(dataset=args.dataset)
        issue = check_bounds(bounds, args.schema, start, end)
        if issue:
            result["reason"] = issue
            return

        first_day, last_day = utc_day(start), utc_day(end - 1)
        after_day = last_day + timedelta(days=1)
        stage = "dataset condition lookup"
        conditions = client.metadata.get_dataset_condition(
            dataset=args.dataset, start_date=first_day.isoformat(), end_date=last_day.isoformat()
        )
        blocked, degraded = check_conditions(conditions, first_day, last_day)
        if blocked:
            result["reason"] = f"Unavailable coverage: {', '.join(blocked)}. Wait or select available dates."
            return
        if degraded:
            result["warnings"].append(f"Degraded Historical coverage: {', '.join(degraded)}.")

        stage = "symbol resolution"
        # Match the SDK's wire spelling, including continuous symbol casing.
        stype = SType(args.stype_in)
        request["symbols"] = symbols_list_to_list(request["symbols"], stype)
        output_type = "raw_symbol" if stype == SType.INSTRUMENT_ID else "instrument_id"
        resolution = client.symbology.resolve(
            dataset=args.dataset, symbols=request["symbols"], stype_in=args.stype_in,
            stype_out=output_type, start_date=first_day.isoformat(), end_date=after_day.isoformat(),
        )
        unresolved = unresolved_symbols(resolution, request, output_type, first_day, after_day)
        if unresolved:
            if stype == SType.PARENT and resolution["status"] == 0:
                result["reason"] = (
                    "Parent lookup returned no verifiable mappings for " + ", ".join(unresolved)
                    + ". Check the contract dates and resolve one parent at a time."
                )
                return
            result["reason"] = (
                f"Unresolved or partially resolved symbols: {', '.join(unresolved)}. "
                f"Correct --stype-in {args.stype_in} or the input symbols."
            )
            return

        stage = "request cost estimate"
        cost = result["cost_usd"] = quote(client, request)
        if stype == SType.PARENT:
            result["warnings"].append(
                "Parent symbols can include spreads. Instrument class S is FUTURE_SPREAD "
                "and F is FUTURE (outright)."
            )
        if cost > args.max_usd:
            result["reason"] = f"Estimated cost ${cost:.6f} exceeds cap ${args.max_usd:.6f}."
        else:
            result["metadata"] = {
                "supported_schemas": supported, "dataset_range": bounds,
                "conditions": conditions, "symbology": resolution,
            }
            result["status"] = "CLEAR"
            result["reason"] = f"Estimated cost ${cost:.6f} is within cap ${args.max_usd:.6f}."
        definition_day = first_day if stype == SType.PARENT and args.quote_definition else None
        add_estimates(client, request, supported, result, definition_day)
    except METADATA_ERRORS:
        if stage == "client initialization":
            result["reason"] = "Cannot initialize Historical. Check DATABENTO_API_KEY in the environment."
        else:
            result["reason"] = f"Unable to verify {stage}. Check request settings and metadata availability."


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    result = {"status": "BLOCKED", "reason": "", "request": {}, "max_usd": 5.0, "warnings": [], "tips": []}
    try:
        args = parser().parse_args(argv)
        result["max_usd"] = args.max_usd if math.isfinite(args.max_usd) else None
        result["request"] = {
            "dataset": args.dataset, "schema": args.schema,
            "symbols": [symbol for item in args.symbols for symbol in item.split(",")],
            "stype_in": args.stype_in, "start": args.start, "end": args.end,
        }
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # SDK warnings can contain raw response content.
            validate_and_quote(args, result)
    except (ValueError, OverflowError):
        result["reason"] = "Invalid or missing arguments. Check dates, cap and required flags with --help."
    return emit(result, "--json" in argv)


if __name__ == "__main__":
    raise SystemExit(main())
