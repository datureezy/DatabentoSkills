"""Offline guardrails using synthetic metadata and records only."""

import base64
import json
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import databento_dbn as dbn
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import escalate, preflight, triage_parity


class NoStdin:
    def read(self, *args, **kwargs):
        raise AssertionError("Tools must not read stdin")

    readline = read
    readlines = read
    __iter__ = read


@pytest.fixture(autouse=True)
def no_credentials_or_stdin(monkeypatch):
    monkeypatch.delenv("DATABENTO_API_KEY", raising=False)
    monkeypatch.setattr(sys, "stdin", NoStdin())


class FakeHistorical:
    """Reusable SDK-shaped client; unsupported operations fail immediately."""

    def __init__(self):
        self.calls = []
        self.mapping_override = None
        self.supported = ["mbo", "mbp-10", "cmbp-1", "mbp-1", "bbo-1s",
                          "bbo-1m", "cbbo-1s", "trades", "ohlcv-1s",
                          "ohlcv-1m", "definition", "status"]
        self.bounds = {"start": "2025-01-01T00:00:00Z",
                       "end": "2025-02-01T00:00:00Z"}
        self.schema_bounds = {}
        self.conditions = [{"date": "2025-01-06", "condition": "available",
                            "last_modified_date": "2025-01-08"}]
        self.unresolved = []
        self.partial = []
        self.prices = {"mbo": 2.0, "definition": 0.25}
        self.metadata = SimpleNamespace(
            list_schemas=self.list_schemas, get_dataset_range=self.get_dataset_range,
            get_dataset_condition=self.get_dataset_condition, get_cost=self.get_cost)
        self.symbology = SimpleNamespace(resolve=self.resolve)
        self.timeseries = SimpleNamespace(get_range=self.forbidden)
        self.batch = SimpleNamespace(submit_job=self.forbidden)

    def record(self, name, kwargs):
        self.calls.append((name, kwargs))

    def list_schemas(self, dataset):
        self.record("list_schemas", {"dataset": dataset})
        return list(self.supported)

    def get_dataset_range(self, dataset):
        self.record("get_dataset_range", {"dataset": dataset})
        return {**self.bounds, "schema": {
            schema: self.schema_bounds.get(schema, dict(self.bounds))
            for schema in self.supported}}

    def get_dataset_condition(self, **kwargs):
        self.record("get_dataset_condition", kwargs)
        return self.conditions

    def resolve(self, **kwargs):
        self.record("resolve", kwargs)
        symbols = kwargs["symbols"]
        output_type = kwargs["stype_out"]
        mappings = {
            symbol: [] if symbol in self.unresolved else [
                {"d0": "2025-01-06", "d1": "2025-01-07",
                 "s": str(101 + i) if output_type == "instrument_id" else "TEST"}]
            for i, symbol in enumerate(symbols)}
        return {
            "result": mappings if self.mapping_override is None else self.mapping_override,
            "symbols": symbols, "stype_in": kwargs["stype_in"],
            "stype_out": output_type, "start_date": "2025-01-06",
            "end_date": "2025-01-07", "partial": self.partial,
            "not_found": self.unresolved,
            "message": "Not found" if self.unresolved else "Partial" if self.partial else "OK",
            "status": 2 if self.unresolved else 1 if self.partial else 0}

    def get_cost(self, **kwargs):
        self.record("get_cost", kwargs)
        return self.prices.get(kwargs["schema"], 1.0)

    @staticmethod
    def forbidden(*args, **kwargs):
        raise AssertionError("Preflight must not retrieve data or submit jobs")

    @property
    def quotes(self):
        return [kwargs for name, kwargs in self.calls if name == "get_cost"]


@pytest.fixture
def fake_historical(monkeypatch):
    client = FakeHistorical()

    def historical(*args, **kwargs):
        assert not args and not kwargs, "No credentials should be passed in tests"
        return client

    monkeypatch.setattr(preflight.db, "Historical", historical)
    return client


def preflight_args(**overrides):
    values = dict(dataset="GLBX.MDP3", schema="mbo", symbols="ESZ5",
                  start="2025-01-06T00:00:00Z", end="2025-01-07T00:00:00Z")
    values.update(overrides)
    argv = []
    for name, value in values.items():
        if value is True:
            argv.append("--" + name.replace("_", "-"))
        elif value is not False and value is not None:
            argv.extend(["--" + name.replace("_", "-"), str(value)])
    return argv


def run_preflight(capsys, *, json_output=True, **overrides):
    args = preflight_args(**overrides)
    if json_output:
        args.append("--json")
    code = preflight.main(args)
    captured = capsys.readouterr()
    return code, json.loads(captured.out) if json_output else captured.out


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("price,code", [(2.0, 0), (5.0, 0), (5.01, 2)])
def test_preflight_cost_cap(fake_historical, capsys, json_output, price, code):
    fake_historical.prices["status"] = price
    actual, output = run_preflight(capsys, schema="status", json_output=json_output)
    assert actual == code
    assert len(fake_historical.quotes) == 1
    status = "CLEAR" if code == 0 else "BLOCKED"
    if json_output:
        assert output["status"] == status
        assert output["cost_usd"] == price
        assert output["max_usd"] == 5.0
        assert output["request"]["symbols"] == ["ESZ5"]
        assert output["request"]["stype_in"] == "raw_symbol"
        assert output["reason"]
        assert not output.get("alternatives") and not output.get("tips")
    else:
        assert status in output and str(price) in output


@pytest.mark.parametrize("failure,expected_calls", [
    ("schema", ["list_schemas"]),
    ("start", ["list_schemas", "get_dataset_range"]),
    ("end", ["list_schemas", "get_dataset_range"]),
    ("pending", ["list_schemas", "get_dataset_range", "get_dataset_condition"]),
    ("missing", ["list_schemas", "get_dataset_range", "get_dataset_condition"]),
    ("symbols", ["list_schemas", "get_dataset_range", "get_dataset_condition", "resolve"]),
])
@pytest.mark.parametrize("json_output", [False, True])
def test_preflight_validation_stops_before_quotes(fake_historical, capsys, failure,
                                                 expected_calls, json_output):
    options = dict(quote_definition=True, stype_in="parent", symbols="ES.FUT")
    expected = failure
    if failure == "schema":
        options.update(dataset="EQUS.MINI", schema="status", symbols="XYZ", stype_in="raw_symbol")
        fake_historical.supported = ["mbp-1", "tbbo", "trades", "definition"]
        expected = "EQUS.MINI"
    elif failure in ("start", "end"):
        fake_historical.schema_bounds["mbo"] = {
            "start": "2025-01-06T12:00:00Z" if failure == "start" else fake_historical.bounds["start"],
            "end": "2025-01-06T12:00:00Z" if failure == "end" else fake_historical.bounds["end"]}
    elif failure in ("pending", "missing"):
        fake_historical.conditions[0]["condition"] = failure
        expected = "2025-01-06"
    else:
        options["symbols"] = "ES.FUT,UNKNOWN"
        fake_historical.unresolved = ["UNKNOWN"]
        expected = "UNKNOWN"
    code, output = run_preflight(capsys, json_output=json_output, **options)
    assert code == 2
    assert [name for name, _ in fake_historical.calls] == expected_calls
    assert not fake_historical.quotes
    text = json.dumps(output) if json_output else output
    assert expected.lower() in text.lower()
    assert "batch.submit_job" not in text and "timeseries.get_range" not in text
    if json_output:
        assert output["status"] == "BLOCKED"
        assert not output.get("alternatives") and not output.get("tips")
    if failure == "schema":
        assert all(schema in text for schema in fake_historical.supported)
    if failure in ("start", "end"):
        assert "2025-01-06" in text and "12:00:00" in text
    if failure == "symbols":
        assert "parent" in text
        reason = output["reason"] if json_output else output
        assert "ES.FUT" not in reason and "UNKNOWN" in reason


def test_preflight_degraded_warns_and_dates_are_correct(fake_historical, capsys):
    fake_historical.conditions[0]["condition"] = "degraded"
    code, output = run_preflight(capsys)
    assert code == 0 and len(fake_historical.quotes) == 1
    assert "degraded" in " ".join(output["warnings"]).lower()
    calls = dict(fake_historical.calls)
    assert str(calls["get_dataset_condition"]["start_date"]) == "2025-01-06"
    assert str(calls["get_dataset_condition"]["end_date"]) == "2025-01-06"
    assert str(calls["resolve"]["end_date"]) == "2025-01-07"


@pytest.mark.parametrize("quote_definition", [False, True])
@pytest.mark.parametrize("json_output", [False, True])
def test_preflight_parent_warning_and_definition_opt_in(fake_historical, capsys,
                                                       quote_definition, json_output):
    code, output = run_preflight(capsys, symbols="ES.FUT", stype_in="parent",
                                 quote_definition=quote_definition, json_output=json_output)
    assert code == 0
    assert [q["schema"] for q in fake_historical.quotes] == (
        ["mbo", "definition"] if quote_definition else ["mbo"])
    text = json.dumps(output) if json_output else output
    assert "spread" in text.lower() and "outright" in text.lower()
    assert "S" in text and "F" in text
    if quote_definition:
        quote = fake_historical.quotes[-1]
        start = datetime.fromisoformat(str(quote["start"]).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(quote["end"]).replace("Z", "+00:00"))
        assert (end - start).total_seconds() == 86400
        if json_output:
            assert output["definition_usd"] == 0.25


def test_preflight_definition_flag_does_not_quote_nonparent(fake_historical, capsys):
    code, _ = run_preflight(capsys, quote_definition=True)
    assert code == 0 and len(fake_historical.quotes) == 1


@pytest.fixture
def expanded_parent(fake_historical):
    fake_historical.mapping_override = {
        "ESH5": [{"d0": "2025-01-06", "d1": "2025-01-07", "s": "101"}],
        "ESH5-ESM5": [{"d0": "2025-01-06", "d1": "2025-01-07", "s": "102"}],
    }
    return fake_historical


def test_expanded_parent_reaches_spend_cap(expanded_parent, capsys):
    code, result = run_preflight(capsys, stype_in="parent", symbols="ES.FUT", max_usd=0.01)
    assert code == 2 and "exceeds cap" in result["reason"]
    assert [q["schema"] for q in expanded_parent.quotes] == ["mbo", "mbp-1", "bbo-1s", "bbo-1m"]
    assert all(q["symbols"] == ["ES.FUT"] and q["stype_in"] == "parent" for q in expanded_parent.quotes)
    assert len(result["alternatives"]) == 3


@pytest.mark.parametrize("case", ["empty", "partial", "not_found", "expired", "malformed", "ambiguous"])
def test_parent_needs_attributable_intervals_before_quotes(expanded_parent, capsys, case):
    client = expanded_parent
    symbols = "ES.FUT"
    if case == "empty":
        client.mapping_override = {}
    elif case == "partial":
        client.partial = ["ES.FUT"]
    elif case == "not_found":
        client.unresolved = ["ES.FUT"]
    elif case == "expired":
        client.mapping_override = {"OLD": [{"d0": "2024-05-01", "d1": "2024-06-01", "s": "5"}]}
    elif case == "malformed":
        client.mapping_override["ESH5"][0]["s"] = "bad-id"
    else:
        symbols = "ES.FUT,NQ.FUT"
    code, result = run_preflight(capsys, stype_in="parent", symbols=symbols, quote_definition=True)
    assert code == 2 and result["status"] == "BLOCKED" and not client.quotes


@pytest.mark.parametrize("json_output", [False, True])
def test_preflight_alternatives_use_lower_tier_then_sort_prices(fake_historical, capsys,
                                                              json_output):
    fake_historical.prices.update({"mbo": 9.0, "mbp-1": 12.0,
                                   "bbo-1s": 3.0, "bbo-1m": 7.0})
    code, output = run_preflight(capsys, json_output=json_output)
    assert code == 2
    assert [q["schema"] for q in fake_historical.quotes] == ["mbo", "mbp-1", "bbo-1s", "bbo-1m"]
    text = json.dumps(output) if json_output else output
    assert "batch.submit_job" in text and "timeseries.get_range" in text
    assert "symbol" in text.lower()
    if json_output:
        assert output["alternatives"] == [
            {"schema": "bbo-1s", "cost_usd": 3.0},
            {"schema": "bbo-1m", "cost_usd": 7.0},
            {"schema": "mbp-1", "cost_usd": 12.0}]
    else:
        assert text.index("bbo-1s") < text.index("bbo-1m") < text.index("mbp-1")


@pytest.mark.parametrize("schema,supported,expected", [
    ("mbo", ["mbo", "mbp-10", "mbp-1"], ["mbp-1"]),
    ("mbo", ["mbo", "mbp-10"], []),
    ("ohlcv-1s", ["ohlcv-1s", "ohlcv-1m"], []),
    ("status", ["status", "trades"], []),
])
def test_preflight_sparse_and_lowest_tiers(fake_historical, capsys, schema, supported, expected):
    fake_historical.supported = supported
    fake_historical.prices[schema] = 9.0
    code, output = run_preflight(capsys, schema=schema)
    assert code == 2
    assert [q["schema"] for q in fake_historical.quotes] == [schema, *expected]
    assert [item["schema"] for item in output.get("alternatives", [])] == expected
    assert bool(output.get("tips")) == (schema != "status")


def test_preflight_under_cap_does_not_quote_alternatives(fake_historical, capsys):
    code, output = run_preflight(capsys, max_usd=2)
    assert code == 0 and len(fake_historical.quotes) == 1
    assert not output.get("alternatives") and not output.get("tips")


def test_preflight_schema_floor_and_utc_precision(fake_historical, capsys):
    client = fake_historical
    client.bounds["start"] = "2013-04-01"
    client.schema_bounds["cmbp-1"] = {"start": "2023-03-28", "end": "2025-01-07T01:00:00+01:00"}
    code, blocked = run_preflight(capsys, dataset="OPRA.PILLAR", schema="cmbp-1", start="2023-03-27")
    assert code == 2 and "2023-03-28" in blocked["reason"] and not client.quotes
    code, clear = run_preflight(capsys, schema="cmbp-1", start="2025-01-05T20:00:00.000000001-05:00")
    assert code == 0
    assert clear["request"]["start"] == "2025-01-06T01:00:00.000000001Z"
    assert client.quotes[0]["start"] == clear["request"]["start"]


def test_preflight_missing_condition_and_partial_resolution(fake_historical, capsys):
    code, blocked = run_preflight(capsys, end="2025-01-07T00:00:00.000000001Z")
    assert code == 2 and "condition" in blocked["reason"].lower()
    fake_historical.partial = ["ESZ5"]
    code, blocked = run_preflight(capsys)
    assert code == 2 and "ESZ5" in blocked["reason"]
    assert not fake_historical.quotes


def test_preflight_mixed_raw_lookup_preserves_valid_mapping(fake_historical, capsys):
    fake_historical.unresolved = ["UNKNOWN"]
    args = preflight_args(dataset="XNAS.ITCH", schema="trades", symbols="XYZ")
    args.insert(args.index("XYZ") + 1, "UNKNOWN")
    assert preflight.main([*args, "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["request"]["symbols"] == ["XYZ", "UNKNOWN"]
    assert "UNKNOWN" in result["reason"] and "XYZ" not in result["reason"]
    assert "raw_symbol" in result["reason"]
    assert not fake_historical.quotes


def test_invalid_range_and_sdk_errors_are_safe_blocks(fake_historical, capsys):
    fake_historical.schema_bounds["mbo"] = {"start": "unknown", "end": "2025-01-07"}
    code, result = run_preflight(capsys)
    assert code == 2 and "range" in result["reason"]

    def unavailable(dataset):
        raise preflight.db.BentoError("sensitive response body")

    fake_historical.metadata.list_schemas = unavailable
    code, result = run_preflight(capsys)
    assert code == 2 and "sensitive" not in json.dumps(result)
    assert not fake_historical.quotes


@pytest.mark.parametrize("stype,symbol,wire,target", [
    ("raw_symbol", " esz5 ", "ESZ5", "instrument_id"),
    ("continuous", "ES.c.0", "ES.c.0", "instrument_id"),
    ("instrument_id", "101", "101", "raw_symbol"),
])
def test_preflight_symbol_spelling(fake_historical, capsys, stype, symbol, wire, target):
    code, result = run_preflight(capsys, stype_in=stype, symbols=symbol)
    assert code == 0 and result["request"]["symbols"] == [wire]
    assert dict(fake_historical.calls)["resolve"]["stype_out"] == target


def test_preflight_failed_alternative_preserves_block(fake_historical, capsys):
    fake_historical.prices.update({"mbo": 20, "bbo-1s": float("nan")})
    code, result = run_preflight(capsys)
    assert code == 2 and "exceeds cap" in result["reason"]
    assert "bbo-1s" in result["warnings"][0]
    assert [q["schema"] for q in result["alternatives"]] == ["mbp-1", "bbo-1m"]


# Local DBN v3 fixtures. All prices, identifiers and timestamps are synthetic.
T0 = 1_736_121_600_000_000_000  # 2025-01-06 UTC
DWELL = (1000, 1250, 980, 50_000_000, 1020, 1170)
OCC = "XYZ   250117C00100000"


def event(i, *, order=False, dwell=None, **overrides):
    ts = T0 + i * 100_000_000
    fields = dict(publisher_id=1, instrument_id=101, ts_event=ts, ts_recv=ts + 500,
                  price=123_500_000_000, size=7, side=dbn.Side.BID, sequence=50 + i * 2,
                  flags=dbn.F_LAST)
    if order:
        fields.update(order_id=300 + i, channel_id=3, action=dbn.Action.ADD)
    else:
        fields.update(depth=0, action=dbn.Action.TRADE)
    fields.update(overrides)
    if dwell is not None:
        fields["ts_out"] = fields["ts_recv"] + dwell
    return (dbn.MBOMsg if order else dbn.TradeMsg)(**fields)


def mapping(symbol=OCC, end=dbn.UNDEF_TIMESTAMP):
    return dbn.SymbolMappingMsg(1, 101, T0, dbn.SType.RAW_SYMBOL, symbol,
                                dbn.SType.INSTRUMENT_ID, "101", T0, end)


def dbn_file(path, records, **kwargs):
    settings = dict(dataset="GLBX.MDP3", start=T0, schema=None, stype_in=dbn.SType.RAW_SYMBOL,
                    stype_out=dbn.SType.INSTRUMENT_ID)
    settings.update(kwargs)
    header = dbn.Metadata(**settings).encode()
    path.write_bytes(header + b"".join(bytes(record) for record in records))
    return str(path)


def pair(tmp_path, live, historical, *, dataset="GLBX.MDP3", sent=False, **history):
    return ["--live", dbn_file(tmp_path / "live.dbn", live, dataset=dataset, ts_out=sent),
            "--historical", dbn_file(tmp_path / "hist.dbn", historical, dataset=dataset, **history)]


def check_triage(capsys, args, verdict, reason, condition="available"):
    if condition:
        args = [*args, "--condition", condition]
    assert triage_parity.main([*args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["verdict"] == verdict
    assert reason.lower() in result["reason"].lower()
    assert triage_parity.main(args) == 0
    output = capsys.readouterr().out
    assert verdict in output and result["reason"] in output
    return result


@pytest.mark.parametrize("sent", [True, False])
def test_clean_mixed_records_shared_channel_gaps(tmp_path, capsys, sent):
    def stream(interval):
        return [event(0, order=True, dwell=interval), event(1, dwell=interval),
                event(2, order=True, channel_id=4, sequence=50, dwell=interval),
                event(3, order=True, sequence=82, dwell=interval)]

    args = pair(tmp_path, stream(900 if sent else None), stream(None), sent=sent)
    result = check_triage(capsys, args, "NO_ISSUE", "match")
    assert result["dwell_ns"]["samples"] == (4 if sent else 0)


def test_wider_historical_window_is_clean_parity(tmp_path, capsys):
    history = [event(i) for i in range(5)]
    args = pair(tmp_path, history[1:-1], history)
    result = check_triage(capsys, args, "NO_ISSUE", "match")
    assert result["filters"] == {"live": {}, "historical": {"outside_overlap": 2}}


@pytest.mark.parametrize("signal", [
    dbn.SystemCode.SLOW_READER_WARNING,
    dbn.ErrorCode.SKIPPED_RECORDS_AFTER_SLOW_READING,
    dbn.ErrorCode.REPLAY_DATA_AGED_OUT,
])
def test_gateway_signal_precedes_loss(tmp_path, capsys, signal):
    cls = dbn.SystemMsg if isinstance(signal, dbn.SystemCode) else dbn.ErrorMsg
    live = [event(0), event(2), cls(T0, "synthetic", code=signal)]
    args = pair(tmp_path, live, [event(i) for i in range(3)])
    check_triage(capsys, args, "L1_LOCAL_ISSUE", signal.name)


@pytest.mark.parametrize("code", [
    dbn.ErrorCode.SKIPPED_RECORDS_AFTER_SLOW_READING,
    dbn.ErrorCode.REPLAY_DATA_AGED_OUT,
])
def test_gateway_error_survives_later_warning(tmp_path, capsys, code):
    live = [
        event(0),
        dbn.SystemMsg(T0 + 1, "lag", code=dbn.SystemCode.SLOW_READER_WARNING),
        dbn.ErrorMsg(T0 + 2, "synthetic error", code=code),
        dbn.SystemMsg(T0 + 3, "more lag", code=dbn.SystemCode.SLOW_READER_WARNING),
    ]
    check_triage(capsys, pair(tmp_path, live, [event(0)]), "L1_LOCAL_ISSUE", code.name)


def test_error_code_two_is_not_system_code_two(tmp_path, capsys):
    error = dbn.ErrorMsg(T0, "synthetic", code=dbn.ErrorCode.API_KEY_DEACTIVATED)
    args = pair(tmp_path, [error, event(0)], [event(0)])
    check_triage(capsys, args, "INCONCLUSIVE", "gateway")


@pytest.mark.parametrize("samples,verdict", [(5, "NO_ISSUE"), (6, "L1_LOCAL_ISSUE")])
def test_dwell_spike_minimum_and_percentiles(tmp_path, capsys, samples, verdict):
    live = [event(i, order=i % 2 == 0, dwell=gap) for i, gap in enumerate(DWELL[:samples])]
    historical = [event(i, order=i % 2 == 0) for i in range(samples)]
    args = pair(tmp_path, live, historical, sent=True)
    result = check_triage(capsys, args, verdict, "spike" if samples == 6 else "match")
    assert result["dwell_ns"] == {"samples": samples, "p50": 1020, "p95": 50_000_000,
                                  "max": 50_000_000, "spike": samples == 6}


def test_undef_ts_out_in_stream_with_timestamps(tmp_path, capsys):
    live = [event(i, dwell=1000) for i in range(6)]
    args = pair(tmp_path, live, [event(i) for i in range(6)], sent=True)
    # Passing UNDEF_TIMESTAMP to the constructor omits the entire 8-byte tail.
    # Keep the tail in this record and set only its value to the wire sentinel.
    path = Path(args[1])
    path.write_bytes(path.read_bytes()[:-8] + dbn.UNDEF_TIMESTAMP.to_bytes(8, "little"))
    result = check_triage(capsys, args, "NO_ISSUE", "match")
    assert result["dwell_ns"]["samples"] == 5


def test_filters_without_dwell(tmp_path, capsys):
    live = [mapping(), event(0, flags=dbn.F_SNAPSHOT | dbn.F_LAST),
            event(1), event(2, ts_recv=T0 + 400_000_000), event(3)]
    args = pair(tmp_path, live, [event(1), event(3)], end=T0 + 350_000_000)
    result = check_triage(capsys, args, "L1_LOCAL_ISSUE", "filter")
    assert result["filters"]["live"] == {"SymbolMappingMsg": 1, "F_SNAPSHOT": 1, "ts_recv_boundary": 1}


@pytest.mark.parametrize("condition", ["degraded", "pending", "missing", None])
def test_unfinalized_history(tmp_path, capsys, condition):
    args = pair(tmp_path, [event(0), event(2)], [event(i) for i in range(3)])
    check_triage(capsys, args, "INCONCLUSIVE", condition or "unknown", condition)


@pytest.mark.parametrize("problem,reason", [
    ("disjoint", "overlap"), ("undefined", "timestamp"), ("bad", "F_BAD_TS_RECV"),
    ("scope", "No Live observations for Historical instrument 202"), ("changed", "unmatched Live"),
])
def test_uncertain_loss(tmp_path, capsys, problem, reason):
    live = [event(0), event(2)]
    history = [event(0), event(1), event(2)]
    if problem == "disjoint":
        live = [event(5), event(6)]
    elif problem == "undefined":
        history[1] = event(1, ts_event=dbn.UNDEF_TIMESTAMP)
    elif problem == "bad":
        history[1] = event(1, flags=dbn.F_BAD_TS_RECV | dbn.F_LAST)
    elif problem == "scope":
        history[1] = event(1, instrument_id=202)
    else:
        live.insert(1, event(1, size=8))
    check_triage(capsys, pair(tmp_path, live, history), "INCONCLUSIVE", reason)


def test_late_subscription_cannot_borrow_another_symbols_coverage(tmp_path, capsys):
    other = [event(0, instrument_id=202), event(4, instrument_id=202)]
    live = [other[0], event(3), other[1]]
    history = [other[0], event(1), event(2), event(3), other[1]]
    check_triage(capsys, pair(tmp_path, live, history), "INCONCLUSIVE", "subscription")


def test_equal_filtered_counts_do_not_hide_an_unseen_instrument(tmp_path, capsys):
    shared = [event(1), event(3)]
    live = [event(0), *shared]
    history = [*shared, event(4, instrument_id=202)]
    result = check_triage(capsys, pair(tmp_path, live, history), "INCONCLUSIVE",
                          "No Live observations for Historical instrument 202")
    assert "subscription" in result["reason"]
    assert result["filters"]["live"] == result["filters"]["historical"] == {"outside_overlap": 1}


def test_empty_live_capture_requests_subscription_check(tmp_path, capsys):
    result = check_triage(capsys, pair(tmp_path, [], [event(0)]), "INCONCLUSIVE", "No Live observations")
    assert "subscription" in result["reason"]


def test_truncated_capture_cannot_authorize_escalation(tmp_path, capsys):
    args = pair(tmp_path, [event(0), event(2), event(3)], [event(i) for i in range(3)])
    path = Path(args[1])
    path.write_bytes(path.read_bytes()[:-1])
    assert triage_parity.main([*args, "--condition", "available", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["verdict"] == "INCONCLUSIVE"


@pytest.mark.parametrize("remove", [False, True])
def test_zero_sequences_tied_events_and_duplicates(tmp_path, capsys, remove):
    a, b, c, d = [event(i, sequence=0, size=n) for i, n in [(0, 1), (1, 2), (1, 3), (2, 4)]]
    live = [a, c, b, d] if remove else [a, c, b, b, d]
    args = pair(tmp_path, live, [a, b, b, c, d], dataset="EQUS.MINI")
    if remove:
        result = check_triage(capsys, args, "L2_ESCALATE", "lacks 1")
        assert result["missing"] == 1 and result["example"]["sequence"] == 0
    else:
        check_triage(capsys, args, "NO_ISSUE", "match")


@pytest.mark.parametrize("case", ["mapped", "expired", "ambiguous", "unmapped", "loss"])
def test_opra_mapping_intervals(tmp_path, capsys, case):
    interval = SimpleNamespace(start_date=date(2025, 1, 6), end_date=date(2025, 1, 7), symbol="991")
    mappings = [SimpleNamespace(raw_symbol=OCC, intervals=[interval])]
    live = [event(i, side=dbn.Side.NONE) for i in range(3) if case != "loss" or i != 1]
    if case != "unmapped":
        live.insert(0, mapping(end=T0 + 100_000_500 if case == "expired" else dbn.UNDEF_TIMESTAMP))
    if case == "ambiguous":
        live.insert(0, mapping(OCC.replace("C", "P")))
    hist = [event(i, instrument_id=991, side=dbn.Side.NONE) for i in range(3)]
    args = pair(tmp_path, live, hist, dataset="OPRA.PILLAR", mappings=mappings)
    if case == "mapped":
        check_triage(capsys, args, "L1_LOCAL_ISSUE", "filter")
    elif case == "loss":
        result = check_triage(capsys, args, "L2_ESCALATE", "lacks 1")
        assert result["example"]["instrument"] == OCC
    else:
        check_triage(capsys, args, "INCONCLUSIVE", "mapping")


def handoff(tmp_path, capsys, verdict="L2_ESCALATE"):
    history = [event(i, order=True) for i in range(3)]
    live = [history[0], history[2]]
    condition = "available"
    if verdict == "NO_ISSUE":
        live = history
    elif verdict == "L1_LOCAL_ISSUE":
        live.append(dbn.SystemMsg(T0, "lag", code=dbn.SystemCode.SLOW_READER_WARNING))
    elif verdict == "INCONCLUSIVE":
        condition = "pending"
    args = pair(tmp_path, live, history)
    assert triage_parity.main([*args, "--condition", condition, "--json"]) == 0
    stdout = capsys.readouterr().out
    assert json.loads(stdout)["verdict"] == verdict
    path = tmp_path / "triage.json"
    path.write_text(stdout)
    return ["--triage", str(path)]


def preflight_file(tmp_path, capsys, **options):
    code, report = run_preflight(capsys, **options)
    path = tmp_path / "preflight.json"
    path.write_text(json.dumps(report))
    return code, ["--preflight", str(path)]


def test_expanded_parent_handoff_checks_actual_child_id(tmp_path, capsys, expanded_parent):
    tri = handoff(tmp_path, capsys)
    code, pre = preflight_file(tmp_path, capsys, stype_in="parent", symbols="ES.FUT")
    assert code == 0
    original = json.loads(Path(pre[1]).read_text())["metadata"]["symbology"]["result"]
    assert original == expanded_parent.mapping_override and "ES.FUT" not in original
    assert escalate.main([*tri, *pre, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["metadata"]["preflight"]["status"] == "CLEAR"
    del expanded_parent.mapping_override["ESH5"]
    code, pre = preflight_file(tmp_path, capsys, stype_in="parent", symbols="ES.FUT")
    assert code == 0
    assert escalate.main([*tri, *pre, "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "REFUSED"


@pytest.mark.parametrize("verdict,hint", [
    ("NO_ISSUE", "match"), ("L1_LOCAL_ISSUE", "reader"), ("INCONCLUSIVE", "normal support question"),
])
def test_non_l2_files_refused_with_guidance(tmp_path, capsys, verdict, hint):
    args = handoff(tmp_path, capsys, verdict)
    assert escalate.main(args) == 2
    output = capsys.readouterr()
    assert output.out == "" and verdict in output.err and hint in output.err
    if verdict == "INCONCLUSIVE":
        assert "condition" in output.err and "status page" in output.err
    assert escalate.main([*args, "--json"]) == 2
    refused = json.loads(capsys.readouterr().out)
    assert set(refused) == {"status", "reason"} and refused["status"] == "REFUSED"
    assert hint in refused["reason"]


def test_l2_alone_clear_and_blocked_preflight(tmp_path, capsys, fake_historical):
    tri = handoff(tmp_path, capsys)
    assert escalate.main(tri) == 0
    brief = capsys.readouterr().out
    for text in ("# L2 incident brief", "Environment", "databento-dbn", "Metadata snapshot",
                 "L2_ESCALATE", "Redacted reproduction command"):
        assert text in brief
    code, pre = preflight_file(tmp_path, capsys)
    assert code == 0
    assert escalate.main([*tri, *pre, "--json"]) == 0
    packet = json.loads(capsys.readouterr().out)
    assert packet["metadata"]["preflight"]["status"] == "CLEAR"
    assert packet["triage"]["example"]["ts_event"] == T0 + 100_000_000
    assert packet["triage"]["missing"] == 1
    assert escalate.main(pre) == 2  # Clear alone cannot authorize an incident.
    assert not capsys.readouterr().out
    code, blocked = preflight_file(tmp_path, capsys, max_usd=0)
    assert code == 2
    assert escalate.main([*tri, *blocked, "--json"]) == 2
    refused = json.loads(capsys.readouterr().out)
    assert refused["status"] == "REFUSED" and "Preflight" in refused["reason"]
    assert "triage" not in refused


@pytest.mark.parametrize("case", [
    "missing", "invalid", "unknown", "incomplete", "force", "not_final", "spike",
    "bad_preflight", "above_cap", "wrong_dataset", "wrong_time", "wrong_id", "unreadable_log",
])
def test_refuse_invalid_evidence(tmp_path, capsys, fake_historical, case):
    args = handoff(tmp_path, capsys)
    path = Path(args[1])
    tri = json.loads(path.read_text())
    if case == "missing":
        path.unlink()
    elif case == "invalid":
        path.write_text("{")
    elif case == "unknown":
        path.write_text('{"verdict":"MAYBE"}')
    elif case == "incomplete":
        path.write_text('{"verdict":"L2_ESCALATE"}')
    elif case == "force":
        args.append("--force")
    elif case == "not_final":
        tri["condition"] = "pending"
        path.write_text(json.dumps(tri))
    elif case == "spike":
        tri["dwell_ns"]["spike"] = True
        path.write_text(json.dumps(tri))
    elif case == "unreadable_log":
        args.extend(["--log-file", str(tmp_path)])
    else:
        _, pre = preflight_file(tmp_path, capsys)
        args.extend(pre)
        path = Path(pre[1])
        data = json.loads(path.read_text())
        if case == "bad_preflight":
            path.write_text("[]")
        elif case == "above_cap":
            data["cost_usd"] = 9
            path.write_text(json.dumps(data))
        elif case == "wrong_dataset":
            data["request"]["dataset"] = "XNAS.ITCH"
            path.write_text(json.dumps(data))
        elif case == "wrong_time":
            data["request"]["end"] = "2025-01-06T00:00:00.100000500Z"
            path.write_text(json.dumps(data))
        elif case == "wrong_id":
            data["metadata"]["symbology"]["result"]["ESZ5"][0]["s"] = "102"
            path.write_text(json.dumps(data))
    assert escalate.main(args) == 2
    output = capsys.readouterr()
    assert not output.out and "REFUSED" in output.err


@pytest.mark.parametrize("include", [False, True])
def test_environment_allowlist_is_independent_of_scrubbing(tmp_path, capsys, monkeypatch, include):
    args = handoff(tmp_path, capsys)
    # Deliberately unrecognizable values prove exclusion, even if regexes miss them.
    monkeypatch.setenv("DATABENTO_API_KEY", "private-api-canary")
    monkeypatch.setenv("GITHUB_TOKEN", "private-github-canary")
    monkeypatch.setenv("HTTPS_PROXY", "private-proxy-canary")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("TZ", "Asia/Seoul")
    if include:
        args.append("--include-env")
    assert escalate.main([*args, "--json"]) == 0
    output = capsys.readouterr()
    assert "private-" not in output.out + output.err
    env = json.loads(output.out)["environment"]
    expected = {"python", "os", "databento", "databento-dbn"}
    assert set(env) == (expected | {"LANG", "TZ"} if include else expected)
    if include:
        assert env["LANG"] == "en_US.UTF-8" and env["TZ"] == "Asia/Seoul"


@pytest.mark.parametrize("json_mode", [False, True])
def test_scrub_explicit_inputs_and_allowed_values(tmp_path, capsys, monkeypatch, json_mode):
    args = handoff(tmp_path, capsys)
    key = "db-" + "Z9_-".join(["A" * 12, "B" * 12]) + "-"
    assert len(key) == 32
    token = base64.b64encode((key + ":").encode()).decode()
    header = f"Authorization: Basic {token}"
    never_run = tmp_path / "unexpected"
    log = tmp_path / "trace.log"
    log.write_text(f"Traceback {key}\n> {header}\nDATABENTO_API_KEY={key}\nGITHUB_TOKEN=other-dummy")
    args.extend(["--command", f"curl 'https://example.invalid/?key={key}' -H '{header}' && touch {never_run}",
                 "--log-file", str(log), "--include-env"])
    monkeypatch.setenv("LANG", f"locale-{key}")
    monkeypatch.setenv("TZ", f"tz-{header.lower()}")
    tri_path = Path(args[1])
    tri = json.loads(tri_path.read_text())
    tri["reason"] += f" {key} {header}"
    tri_path.write_text(json.dumps(tri))
    if json_mode:
        args.append("--json")
    assert escalate.main(args) == 0
    output = capsys.readouterr()
    for secret in (key, token, token.lower(), "other-dummy"):
        assert secret not in output.out + output.err
    assert not never_run.exists()
    for text in ("Traceback [REDACTED]", "key=[REDACTED]", "Authorization: Basic [REDACTED]",
                 "locale-[REDACTED]", "tz-authorization: basic [REDACTED]"):
        assert text in output.out
    if json_mode:
        data = json.loads(output.out)
        for name in ("command", "log"):
            assert data[name].count("[REDACTED]") >= 2
        assert data["triage"]["reason"].count("[REDACTED]") == 2


def test_errors_never_echo_secret_inputs(tmp_path, capsys):
    key = "db-" + "A" * 29
    for args in (["--triage", str(tmp_path / key)], ["--triage", "x", "--force", key]):
        assert escalate.main(args) == 2
        output = capsys.readouterr()
        assert "REFUSED" in output.err and key not in output.err + output.out


@pytest.mark.parametrize("tool", ["preflight", "escalate"])
def test_closed_stdin_missing_args(tool):
    path = Path(__file__).resolve().parents[1] / "scripts" / f"{tool}.py"
    result = subprocess.run([sys.executable, "-B", str(path), "--json"], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 2
    assert json.loads(result.stdout)["status"] in {"BLOCKED", "REFUSED"}
    assert not result.stderr
