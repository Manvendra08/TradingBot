import json
import logging
import sqlite3
from datetime import datetime
from unittest.mock import patch

import pytest

from src.engine.scan_sentinel import (
    ScanDiagnostic,
    ScanRunRecorder,
    _check_rules,
    _execute_self_healing,
    run_sentinel,
)


@pytest.fixture(autouse=True)
def isolated_sentinel(tmp_path, monkeypatch):
    from src.models import schema

    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "bot.db")
    schema.init_db()
    monkeypatch.setattr("config.holidays._DYNAMIC_HOLIDAYS_LOADED", True)
    monkeypatch.setattr("config.runtime_config.RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr("src.engine.scan_sentinel.RUNS_FILE", tmp_path / "latest.jsonl")
    monkeypatch.setattr("src.alerts.telegram_dispatcher.send_text", lambda text: False)


@pytest.fixture
def clean_report():
    return {
        "symbol": "NIFTY",
        "timestamp_ist": "2030-07-09T20:00:00+05:30",
        "scan_duration_ms": 15000,
        "underlying_price": 24000.0,
        "expiry": "2030-07-16",
        "source": "shoonya",
        "total_strikes": 40,
        "zero_ltp_strikes": 2,
        "zero_oi_strikes": 5,
        "llm_action": "GO_SHORT",
        "llm_instrument": "NIFTY 24000 PE",
        "llm_entry_premium": 150.0,
        "llm_target_1": 250.0,
        "llm_target_2": 350.0,
        "llm_stop_loss": 80.0,
        "trade_decision_status": "TRIGGERED",
        "trade_decision_reason": "AI Signal",
        "llm_lots": 1,
        "delta": -0.45,
        "theta": -12.5,
        "vega": 8.2,
        "warnings": [],
        "errors": [],
        "log_lines": ["Info message 1", "Info message 2"],
        "is_test": False,
        "status": "COMPLETED",
    }


def test_check_rules_clean(clean_report):
    flags = _check_rules(clean_report)
    assert len(flags) == 0


def test_check_rules_premium_is_underlying(clean_report):
    # Set target premium within 5% of underlying index spot (24000)
    clean_report["llm_target_1"] = 24100.0
    flags = _check_rules(clean_report)
    assert len(flags) == 1
    assert flags[0].rule == "R1_PREMIUM_IS_UNDERLYING"
    assert flags[0].severity == "CRITICAL"


def test_check_rules_high_error_rate(clean_report):
    clean_report["errors"] = ["Error 1", "Error 2", "Error 3"]
    flags = _check_rules(clean_report)
    assert len(flags) == 1
    assert flags[0].rule == "R2_HIGH_ERROR_RATE"
    assert flags[0].severity == "WARNING"


def test_check_rules_dead_option_chain(clean_report):
    clean_report["zero_ltp_strikes"] = 35  # 35 out of 40 strikes are zero
    flags = _check_rules(clean_report)
    assert len(flags) == 1
    assert flags[0].rule == "R3_DEAD_OPTION_CHAIN"
    assert flags[0].severity == "WARNING"


def test_check_rules_slow_scan(clean_report):
    clean_report["scan_duration_ms"] = 125000  # 125s
    flags = _check_rules(clean_report)
    assert len(flags) == 1
    assert flags[0].rule == "R4_SLOW_SCAN"
    assert flags[0].severity == "WARNING"


def test_check_rules_option_type_mismatch(clean_report):
    # Index short calls are valid. Review an ambiguous non-index CORE plan.
    clean_report["llm_instrument"] = "NIFTY 24000 CE"
    assert not _check_rules(clean_report)
    clean_report.update(symbol="EXAMPLE", llm_instrument="EXAMPLE 24000 CE")
    flags = _check_rules(clean_report)
    assert len(flags) == 1
    assert flags[0].rule == "R5_OPTION_TYPE_MISMATCH"
    assert flags[0].severity == "WARNING"


def test_check_rules_premium_out_of_bounds(clean_report):
    clean_report["llm_entry_premium"] = 6000.0
    clean_report["llm_target_1"] = 8000.0
    clean_report["llm_target_2"] = 9000.0
    clean_report["llm_stop_loss"] = 4000.0
    flags = _check_rules(clean_report)
    assert len(flags) == 1
    assert flags[0].rule == "R6_PREMIUM_OUT_OF_BOUNDS"
    assert flags[0].severity == "CRITICAL"


@patch("src.engine.llm_enrichment._call_llm_api")
@patch("src.engine.scan_sentinel._persist_sentinel_incident")
def test_run_sentinel_diagnostics(mock_persist, mock_llm, clean_report):
    # Trigger R1 flag
    clean_report["llm_target_1"] = 24100.0

    mock_diag = ScanDiagnostic(
        anomaly_summary="SENSEX target premium equals spot price",
        root_cause="Illiquid contract returning spot LTP",
        impact="Order placed at ₹24,100 instead of ₹250",
        severity="CRITICAL",
        recommended_action="SKIP_TRADE",
        reasoning="Target 1 is equal to underlying spot index",
    )
    mock_llm.return_value = mock_diag

    with (
        patch.dict("os.environ", {"SENTINEL_HEAL_ENABLED": "true"}),
        patch("src.engine.scan_sentinel.stamp_health") as mock_stamp,
    ):
        diag = run_sentinel(clean_report)

        assert diag is not None
        assert diag.anomaly_summary == "SENSEX target premium equals spot price"
        assert diag.recommended_action == "SKIP_TRADE"

        # Verify persistence and stamp health calls
        mock_persist.assert_called_once()
        assert mock_stamp.call_count == 2
        calls = [c[0] for c in mock_stamp.call_args_list]
        assert any(c[0] == "last_scan_NIFTY" for c in calls)


def test_execute_self_healing_clear_cache(clean_report):
    diag = ScanDiagnostic(
        anomaly_summary="Poisoned LLM cache",
        root_cause="Transient error",
        impact="None",
        severity="WARNING",
        recommended_action="CLEAR_CACHE",
        reasoning="Test",
    )

    with patch("src.engine.llm_enrichment._VERDICT_CACHE", {"NIFTY": {"entry_premium": 100.0}}):
        from src.engine.llm_enrichment import _VERDICT_CACHE

        assert "NIFTY" in _VERDICT_CACHE
        _execute_self_healing("NIFTY", diag, clean_report)
        assert "NIFTY" not in _VERDICT_CACHE


def test_scan_run_recorder_captured_logs():
    recorder = ScanRunRecorder("NIFTY")
    with recorder:
        logging.getLogger("nsebot").warning("Test log statement 1")
        logging.getLogger("nsebot.sub").warning("Test log statement 2")

    assert len(recorder.captured_logs) == 2
    assert "Test log statement 1" in recorder.captured_logs[0]
    assert "Test log statement 2" in recorder.captured_logs[1]


@pytest.mark.parametrize(
    ("changes", "rule"),
    [
        ({"expiry": "2030-07-08"}, "R7_EXPIRED_CONTRACT"),
        ({"expiry": "09-Jul-2030"}, None),
        ({"llm_lots": 0}, "R14_LOT_SIZE_ZERO_OR_NEGATIVE"),
        ({"llm_lots": None, "delta": None, "theta": 0, "vega": 0}, None),
        ({"delta": 0, "theta": 0, "vega": 0}, "R21_GREEKS_CALCULATION_FAILED"),
        ({"llm_instrument": "NIFTY 16Jul 24000 PE"}, None),
        ({"llm_instrument": "NIFTY 16Jul FUT", "llm_target_1": 100, "delta": 0, "theta": 0, "vega": 0}, None),
        ({"llm_action": "NO_TRADE", "llm_confidence": 10, "llm_target_1": 70}, None),
        ({"execution_source": "CORE_TFSS", "llm_instrument": "NIFTY 24000 CE", "llm_target_1": 80}, None),
        ({"llm_action": "SELL_PE", "llm_target_1": 80, "llm_stop_loss": 225}, None),
        ({"llm_target_1": 80}, "R8_INVERSE_TARGET_SL"),
        ({"llm_stop_loss": 23900}, None),
        ({"iv_percentile_timestamp": "2030-07-02T18:00:00+05:30"}, "R18_IV_PERCENTILE_MISSING_OR_STALE"),
        ({"status": "CRASHED", "underlying_price": 0}, "R10_PIPELINE_CRASH"),
        ({"status": "DATA_REJECTED"}, "R24_DATA_REJECTED"),
        ({"status": "FETCH_FAILED"}, "R3_DEAD_OPTION_CHAIN"),
    ],
)
def test_rule_boundaries(clean_report, changes, rule):
    flags = _check_rules({**clean_report, **changes})
    assert [f.rule for f in flags] == ([rule] if rule else [])


def test_mcx_entry_guard_uses_signal_expiry_and_ist(clean_report):
    clean_report.update(symbol="NATURALGAS", expiry="2030-07-09", dte=0, timestamp_ist="2030-07-09T14:30:00Z")
    assert [flag.rule for flag in _check_rules(clean_report)] == ["R19_MCX_AFTER_CUTOFF_TIME"]
    assert not _check_rules({**clean_report, "trade_decision_status": "BLOCKED"})
    assert not _check_rules({**clean_report, "expiry": "2030-08-09"})
    assert not _check_rules({**clean_report, "timestamp_ist": "2030-07-09T14:29:59Z"})


def test_revised_expiring_index_session():
    from src.engine.scan_sentinel import _in_session

    ts = datetime.fromisoformat("2026-12-08T15:42:00+05:30")
    assert not _in_session("NIFTY", ts, ts.date())
    assert _in_session("NIFTY", ts, None)
    assert _in_session("EXAMPLE", ts, ts.date())
    assert not _in_session("NIFTY", ts.replace(minute=45), None)


def test_builder_retains_evidence_without_fabricating_premium_or_lots():
    from src.engine.pipeline import _build_sentinel_report

    report = _build_sentinel_report(
        "NIFTY",
        scan_duration_ms=123,
        underlying_price=24000,
        expiry="2030-07-16",
        source="example",
        is_test=False,
        errors=[],
        warnings=[],
        fetcher_errors=[],
        opt_rows=[{"strike": 24000, "option_type": "PE", "delta": -0.5, "expiry": "2030-07-23"}],
        llm_verdict={
            "action": "GO_SHORT",
            "instrument": "NIFTY 24,000 PE 16Jul",
            "target_1": "Underlying 23,900",
            "entry_premium_range": "140-145",
            "confidence": 30,
        },
        intel={"trade_decision": {"status": "TRIGGERED_CORE", "lots": 0}},
        scan_context={"snapshot_id": "snap_test"},
    )
    assert report["llm_target_1"] is None and report["llm_entry_premium"] == 140
    assert report["snapshot_id"] == "snap_test" and report["delta"] == -0.5
    assert {f.rule for f in _check_rules(report)} == {
        "R13_CROSS_EXPIRY_STRIKE_MISMATCH",
        "R14_LOT_SIZE_ZERO_OR_NEGATIVE",
        "R17_CONFIDENCE_BELOW_THRESHOLD",
    }


def test_frozen_price_requires_three_prior_scans(clean_report):
    from src.models.schema import get_conn

    clean_report.update(
        symbol="STALENESS",
        fetched_at="2026-12-09T05:30:00+00:00",
        expiry="2026-12-15",
        timestamp_ist="2026-12-09T11:00:00+05:30",
    )
    with get_conn() as conn:
        conn.executemany(
            "INSERT INTO scan_summaries (symbol, expiry, underlying, fetched_at) VALUES ('STALENESS', '2026-12-15', 24000, ?)",
            [(f"2026-12-09T05:{minute}:00+00:00",) for minute in (20, 25, 30)],
        )
    assert not _check_rules(clean_report)
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO scan_summaries (symbol, expiry, underlying, fetched_at) "
            "VALUES ('STALENESS', '2026-12-15', 24000, '2026-12-09T05:15:00+00:00')"
        )
    assert [f.rule for f in _check_rules(clean_report)] == ["R23_STALE_UNDERLYING_PRICE"]
    assert not _check_rules({**clean_report, "is_fallback": True})


def test_history_migrates_and_preserves_old_scans(tmp_path, monkeypatch, clean_report):
    from src.models import schema

    db = tmp_path / "legacy.db"
    monkeypatch.setattr(schema, "DB_PATH", db)
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE sentinel_scan_runs (
            id INTEGER PRIMARY KEY, ts TEXT, symbol TEXT, source TEXT, underlying_price REAL,
            expiry TEXT, total_strikes INTEGER, zero_ltp_strikes INTEGER, zero_oi_strikes INTEGER,
            llm_action TEXT, llm_instrument TEXT, flags TEXT, flag_count INTEGER, report_mode TEXT)""")
        conn.execute("INSERT INTO sentinel_scan_runs (ts, symbol) VALUES ('old', 'NIFTY')")
    conn.close()
    schema.init_db()
    schema.init_db()
    clean_report["snapshot_id"] = "snap_test"
    with patch("src.engine.scan_sentinel.get_sentinel_report_mode", return_value="anomalies"):
        run_sentinel(clean_report)
    with patch("src.engine.scan_sentinel.get_sentinel_report_mode", return_value="full"):
        run_sentinel(clean_report)
    with schema.get_conn(read_only=True) as conn:
        history = conn.execute("SELECT ts, snapshot_id FROM sentinel_scan_runs ORDER BY id").fetchall()
    assert [tuple(row) for row in history] == [("old", None), (clean_report["timestamp_ist"], "snap_test")]


def test_provider_failure_preserves_evidence(clean_report, tmp_path):
    from src.models.schema import get_conn

    clean_report.update(
        snapshot_id="snap_fallback",
        llm_target_1=24000,
        errors=["a", "b", "c"],
        log_lines=["never-forward-this"],
    )
    with patch("src.engine.llm_enrichment._call_llm_api", return_value=None) as llm:
        diag = run_sentinel(clean_report)
    assert diag.severity == "CRITICAL" and diag.recommended_action == "ALERT_ONLY"
    prompt = llm.call_args.args[1]
    assert "never-forward-this" not in prompt and "snap_fallback" in prompt
    assert "F133" not in prompt and len(prompt) < 12000
    with get_conn(read_only=True) as conn:
        row = conn.execute("SELECT * FROM sentinel_incidents ORDER BY id DESC LIMIT 1").fetchone()
    meta = json.loads(row["diagnostics_json"])
    assert meta["diagnostic_source"] == "RULES" and not row["action_executed"]
    assert meta["snapshot_id"] == "snap_fallback" and not meta["telegram_queued"]
    latest = json.loads((tmp_path / "latest.jsonl").read_text())
    assert latest["triggered_rules"] == meta["triggered_rules"]
    assert latest["severity"] == "CRITICAL"


def test_test_reports_and_late_results_do_not_replace_latest(clean_report, tmp_path):
    with patch("src.engine.scan_sentinel.stamp_health") as stamp:
        run_sentinel({**clean_report, "is_test": True, "status": "CRASHED"})
        assert not (tmp_path / "latest.jsonl").exists()
        run_sentinel(clean_report)
        run_sentinel({**clean_report, "timestamp_ist": "2030-07-09T19:59:00+05:30"})
        stamp.assert_called_once()
    assert (
        json.loads((tmp_path / "latest.jsonl").read_text())["timestamp_ist"] == clean_report["timestamp_ist"]
    )


def test_early_failure_integration(tmp_path):
    from src.engine.pipeline import _report_scan_failure

    packet = {"symbol": "NIFTY", "snapshot_id": "snap_crash"}
    with (
        patch("src.engine.pipeline.pipeline_io_executor.submit", side_effect=lambda fn, report: fn(report)),
        patch("src.engine.scan_sentinel._run_ai_diagnostic") as ai,
    ):
        _report_scan_failure(packet, "CRASHED", "ValueError")
    ai.assert_not_called()
    assert packet["_scan_failed"]
    latest = json.loads((tmp_path / "latest.jsonl").read_text())
    assert latest["triggered_rules"] == ["R10_PIPELINE_CRASH"] and latest["snapshot_id"] == "snap_crash"


@pytest.mark.asyncio
async def test_sentinel_dashboard_contract(clean_report, tmp_path, monkeypatch):
    import dashboard_server
    from src.models import schema

    monkeypatch.setattr(dashboard_server, "DB_PATH", schema.DB_PATH)
    monkeypatch.setattr(dashboard_server, "DATA_DIR", tmp_path)
    (tmp_path / "sentinel").mkdir()
    path = tmp_path / "sentinel" / "latest.jsonl"
    monkeypatch.setattr("src.engine.scan_sentinel.RUNS_FILE", path)
    run_sentinel({**clean_report, "status": "CRASHED", "snapshot_id": "snap_api"})
    runs = json.loads((await dashboard_server.sentinel_runs()).body)
    incidents = json.loads((await dashboard_server.sentinel_incidents()).body)
    assert runs[0]["snapshot_id"] == incidents[0]["snapshot_id"] == "snap_api"
    assert runs[0]["triggered_rules"] == incidents[0]["triggered_rules"] == ["R10_PIPELINE_CRASH"]
    assert incidents[0]["diagnostic_source"] == "RULES"
    assert isinstance(runs[0]["session_open"], bool)
    path.write_text("invalid data")
    assert (await dashboard_server.sentinel_runs()).status_code == 503


def test_warning_cannot_trigger_healing(clean_report):
    diag = ScanDiagnostic(
        anomaly_summary="Chain issue",
        root_cause="Unknown",
        impact="Review",
        severity="CRITICAL",
        recommended_action="PAUSE_SYMBOL",
        reasoning="R3",
    )
    with (
        patch("src.engine.scan_sentinel._run_ai_diagnostic", return_value=diag),
        patch("src.engine.scan_sentinel.is_sentinel_heal_enabled", return_value=True),
        patch("src.engine.scan_sentinel.stamp_health") as stamp,
    ):
        result = run_sentinel({**clean_report, "zero_ltp_strikes": 39})
    assert result.recommended_action == "ALERT_ONLY" and result.severity == "WARNING"
    stamp.assert_called_once()
    assert stamp.call_args.args[:2] == ("sentinel_NIFTY", "DEGRADED")


@pytest.mark.parametrize("outcome", ["success", "error", "cancel", "empty"])
def test_async_report_is_submitted_once(outcome):
    from concurrent.futures import Future

    from src.engine.pipeline import _schedule_sentinel

    future = Future()
    with patch("src.engine.pipeline.pipeline_io_executor.submit") as submit:
        _schedule_sentinel(
            future,
            symbol="NATURALGAS",
            scan_duration_ms=91000,
            opt_rows=[],
            underlying_price=350,
            expiry="2030-07-28",
            source="sample",
            llm_verdict=None,
            intel=None,
            scan_context={"current_expiry": "2030-06-28", "snapshot_id": "snap_async"},
            is_test=False,
            warnings=[],
            errors=[],
            fetcher_errors=[],
        )
        submit.assert_not_called()
        if outcome == "cancel":
            future.cancel()
        elif outcome == "error":
            future.set_exception(ValueError("No verdict"))
        else:
            future.set_result({"action": "NO_TRADE"} if outcome == "success" else None)
        submit.assert_called_once()
        report = submit.call_args.args[1]
        assert report["scan_duration_ms"] == 91000
        assert report["llm_action"] == ("NO_TRADE" if outcome == "success" else None)
        assert report["snapshot_id"] == "snap_async" and report["expiry"] == "2030-07-28"


def test_recorder_metadata_excludes_concurrent_workers_and_message_contents():
    from threading import Thread

    logger = logging.getLogger("nsebot.sample")
    with ScanRunRecorder("NIFTY", metadata_only=True) as recorder:
        worker = Thread(target=logger.error, args=("unrelated symbol",))
        worker.start()
        worker.join()
        logger.warning("private warning")
        logger.error("private exception")
    assert recorder.captured_logs == []
    assert recorder.errors == ["ERROR nsebot.sample"]
    assert recorder.warnings == ["WARNING nsebot.sample"]


def test_runbook_tracks_implemented_rule_ids():
    import inspect
    import re

    from src.engine.scan_sentinel import KB_FILE

    pattern = r"\bR\d+_[A-Z0-9_]+\b"
    implemented = set(re.findall(pattern, inspect.getsource(_check_rules)))
    documented = re.findall(pattern, KB_FILE.read_text(encoding="utf-8"))
    assert implemented == set(documented) and len(documented) == len(implemented)


def test_newer_scan_prevents_late_health_action(clean_report):
    from src.engine.scan_sentinel import emit_scan_run_report, report_from_dict

    diag = ScanDiagnostic(
        anomaly_summary="Late result",
        root_cause="Unknown",
        impact="Review",
        severity="CRITICAL",
        recommended_action="PAUSE_SYMBOL",
        reasoning="R1",
    )
    emit_scan_run_report(report_from_dict({**clean_report, "timestamp_ist": "2030-07-09T20:05:00+05:30"}))
    with patch("src.engine.scan_sentinel.stamp_health") as stamp:
        assert not _execute_self_healing("NIFTY", diag, clean_report)
        stamp.assert_not_called()


def test_empty_chain_is_critical_for_an_option_entry(clean_report):
    flags = _check_rules({**clean_report, "total_strikes": 0})
    assert [(f.rule, f.severity) for f in flags] == [("R3_DEAD_OPTION_CHAIN", "CRITICAL")]
