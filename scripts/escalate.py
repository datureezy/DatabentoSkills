"""Build a redacted L2 brief from local JSON evidence. Nothing is sent."""

import argparse
from datetime import datetime, timezone
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import platform
import re
import sys


REFUSALS = {
    "NO_ISSUE": "Stop at L1. Comparable records match.",
    "L1_LOCAL_ISSUE": "Stop at L1. Correct the reader or comparison settings and repeat triage.",
    "INCONCLUSIVE": (
        "Verify the dataset condition and service status page. If coverage stays stale or evidence "
        "is missing, open a normal support question with manual context and sanitized timestamps."
    ),
}
API_KEY = re.compile(r"db-[A-Za-z0-9_-]{29,}")
BASIC = re.compile(r"""(?i)(authorization["']?\s*[:=]\s*["']?basic\s+)[A-Za-z0-9+/_=-]+""")
ASSIGNMENT = re.compile(r"""(?im)\b((?:DATABENTO_API_KEY|GITHUB_TOKEN)\s*=\s*["']?)[^\s"']+""")


def redact(value):
    value = BASIC.sub(r"\1[REDACTED]", value)
    value = ASSIGNMENT.sub(r"\1[REDACTED]", value)
    return API_KEY.sub("[REDACTED]", value)


class Refused(Exception):
    """Only fixed, safe explanations may be passed to the output handler."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse errors can echo credentials in a bad command line.
        raise Refused("Supply --triage PATH and supported flags only. See --help.")


def arguments(argv):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--triage", type=Path, required=True, help="L2_ESCALATE JSON from triage_parity.py")
    parser.add_argument("--preflight", type=Path, help="Optional CLEAR JSON from preflight.py")
    parser.add_argument("--command", help="Reproduction text to redact. Never executed.")
    parser.add_argument("--log-file", type=Path, help="Local UTF-8 log to redact")
    parser.add_argument("--include-env", action="store_true", help="Include only LANG and TZ when set")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of Markdown")
    return parser.parse_args(argv)


def read_text(path, label):
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        pass
    raise Refused(f"Supply a readable local UTF-8 file for {label}.")


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def evidence(path, label):
    try:
        data = json.loads(read_text(path, label), object_pairs_hook=unique_fields)
        if isinstance(data, dict):
            return data
    except (ValueError, RecursionError):
        pass
    raise Refused(f"Supply a valid JSON object for {label}.")


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate_triage(tri):
    verdict = tri.get("verdict")
    if isinstance(verdict, str) and verdict in REFUSALS:
        raise Refused(f"{verdict} — {REFUSALS[verdict]}")
    if verdict != "L2_ESCALATE":
        raise Refused("Only an L2_ESCALATE triage report qualifies.")
    start, end = tri["overlap_ns"]
    example = tri["example"]
    event = example["ts_event"]
    if not (
        nonempty(tri["reason"]) and nonempty(tri["dataset"])
        and tri["condition"] == "available" and tri["dwell_ns"]["spike"] is False
        and type(tri["missing"]) is int and tri["missing"] > 0
        and all(type(t) is int for t in (start, event, end)) and 0 <= start < event < end
        and example["type"] in ("TradeMsg", "MBOMsg")
        and (nonempty(example["instrument"]) or example["instrument"] == example["historical_id"])
        and type(example["historical_id"]) is int and example["historical_id"] > 0
        and type(example["ts_recv"]) is int and 0 <= example["ts_recv"] < 2**64 - 1
        and type(example["sequence"]) is int and example["sequence"] >= 0
    ):
        raise Refused("Incomplete or conflicting L2 evidence. Repeat triage.")


def preflight_snapshot(pre, tri):
    if __package__:
        from .preflight import mappings_by_input, utc_ns
    else:
        from preflight import mappings_by_input, utc_ns

    if pre.get("status") != "CLEAR":
        raise Refused("Preflight must be CLEAR. Resolve its block before escalation.")
    request = pre["request"]
    metadata = pre["metadata"]
    cost, cap = pre["cost_usd"], pre["max_usd"]
    symbol_info = metadata["symbology"]
    mappings = mappings_by_input(symbol_info, request)
    example = tri["example"]
    expected_schema = "mbo" if example["type"] == "MBOMsg" else "trades"
    # Historical MBO/trades requests and mappings use the receive timestamp.
    recv = example["ts_recv"]
    day = datetime.fromtimestamp(recv // 10**9, timezone.utc).date().isoformat()
    bounds = metadata["dataset_range"]["schema"][expected_schema]
    start, end = utc_ns(request["start"]), utc_ns(request["end"])
    instrument = str(example["historical_id"])
    mapped_ids = {
        symbol if request["stype_in"] == "instrument_id" else interval["s"]
        for symbol in request["symbols"] for interval in mappings.get(symbol, [])
        if interval["d0"] <= day < interval["d1"]
    }
    if not (
        all(type(x) in (int, float) and math.isfinite(x) for x in (cost, cap)) and 0 <= cost <= cap
        and request["dataset"] == tri["dataset"] and request["schema"] == expected_schema
        and isinstance(request["symbols"], list) and request["symbols"]
        and all(nonempty(s) and mappings.get(s) for s in request["symbols"])
        and not symbol_info["partial"] and not symbol_info["not_found"]
        and nonempty(request["stype_in"]) and instrument in mapped_ids
        and utc_ns(bounds["start"]) <= start <= recv < end <= utc_ns(bounds["end"])
        and [row["condition"] for row in metadata["conditions"] if row["date"] == day] == ["available"]
    ):
        raise Refused("The supplied preflight conflicts with the triage evidence. Check coverage and spend.")
    return {
        "status": "CLEAR", "cost_usd": cost, "max_usd": cap,
        "request": {k: request[k] for k in ("dataset", "schema", "symbols", "stype_in", "start", "end")},
        "schema_range": bounds,
    }


def build_packet(args):
    tri = evidence(args.triage, "--triage")
    validate_triage(tri)
    snapshot = {k: tri[k] for k in ("dataset", "condition", "overlap_ns", "dwell_ns")}
    if args.preflight:
        snapshot["preflight"] = preflight_snapshot(evidence(args.preflight, "--preflight"), tri)
    environment = {
        "python": platform.python_version(), "os": platform.system(),
        "databento": version("databento"), "databento-dbn": version("databento-dbn"),
    }
    if args.include_env:
        environment.update({key: os.environ[key] for key in ("LANG", "TZ") if key in os.environ})
    packet = {
        "environment": environment, "metadata": snapshot,
        "triage": {k: tri[k] for k in ("verdict", "reason", "missing", "example")},
        "command": args.command or "No command supplied.",
    }
    if args.log_file:
        packet["log"] = read_text(args.log_file, "--log-file")
    return scrub(packet)


def scrub(value):
    # Clean decoded strings before Markdown or JSON escaping can obscure headers.
    if isinstance(value, dict):
        return {redact(k): scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return redact(value) if isinstance(value, str) else value


def markdown(packet):
    def block(text):
        # Keep untrusted values in indented code blocks, even if they contain fences.
        return "\n".join("    " + line for line in text.splitlines())

    meta, tri = packet["metadata"], packet["triage"]
    sample = tri["example"]
    first, last = meta["overlap_ns"]
    details = [f"{meta['dataset']}  Historical {meta['condition']}",
               f"Event overlap (ns)  {first} to {last}",
               f"Live dwell (ns)  {json.dumps(meta['dwell_ns'], allow_nan=False)}"]
    if "preflight" in meta:
        pre = meta["preflight"]
        request = pre["request"]
        details.extend([f"Preflight CLEAR  ${pre['cost_usd']} against ${pre['max_usd']} cap",
                        f"{request['schema']}  {request['stype_in']}  {', '.join(request['symbols'])}",
                        f"Request UTC  [{request['start']}, {request['end']})"])
    sections = [
        "# L2 incident brief",
        "## Environment and SDK versions",
        block("  ".join(f"{k}={v}" for k, v in packet["environment"].items())),
        "## Metadata snapshot", block("\n".join(details)),
        "## Triage verdict", block(f"{tri['verdict']} — {tri['reason']}\n"
                                   f"Example  {sample['type']}  instrument={sample['instrument']}  "
                                   f"ts_event={sample['ts_event']}  sequence={sample['sequence']}"),
        "## Redacted reproduction command", block(packet["command"]),
    ]
    if "log" in packet:
        sections.extend(["## Redacted log", block(packet["log"])])
    return "\n\n".join(sections)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    try:
        args = arguments(argv)
        packet = build_packet(args)
        print(json.dumps(packet, allow_nan=False) if args.json else markdown(packet))
        return 0
    except Refused as exc:
        reason = str(exc)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError, RecursionError):
        reason = "Missing, invalid or conflicting evidence. Repeat triage and any supplied preflight."
    if "--json" in argv:
        print(json.dumps({"status": "REFUSED", "reason": reason}))
    else:
        print(f"REFUSED — {reason}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
