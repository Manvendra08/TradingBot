import json
import pytest
from config.runtime_config import load_runtime_config, save_runtime_config, RUNTIME_CONFIG_PATH

def test_load_runtime_config_corrupt_file_returns_fail_closed_defaults(tmp_path, monkeypatch):
    bad_config_file = tmp_path / "runtime_config.json"
    bad_config_file.write_text("{ invalid json ...", encoding="utf-8")
    monkeypatch.setattr("config.runtime_config.RUNTIME_CONFIG_PATH", bad_config_file)

    cfg = load_runtime_config()
    assert cfg["live_shadow_mode"] is True
    assert cfg["live_broker_disabled"] is True
    assert cfg["trading_paused"] is True
    assert cfg["live_ai_exit_advisor_enabled"] is False

def test_save_runtime_config_validates_types(tmp_path, monkeypatch):
    config_file = tmp_path / "runtime_config.json"
    monkeypatch.setattr("config.runtime_config.RUNTIME_CONFIG_PATH", config_file)

    with pytest.raises(ValueError, match="live_ai_decision_mode"):
        save_runtime_config({"live_ai_decision_mode": "invalid_mode"})

    with pytest.raises(TypeError, match="must be a boolean"):
        save_runtime_config({"live_broker_disabled": "not_a_bool"})


def test_load_runtime_config_missing_file_returns_fail_closed_defaults(tmp_path, monkeypatch):
    missing_file = tmp_path / "non_existent_config.json"
    monkeypatch.setattr("config.runtime_config.RUNTIME_CONFIG_PATH", missing_file)

    cfg = load_runtime_config()
    assert cfg["live_shadow_mode"] is True
    assert cfg["live_broker_disabled"] is True
    assert cfg["trading_paused"] is True
    assert cfg["live_enabled_broker_symbols"] == []
    assert cfg["paper_enabled_symbols"] == []


def test_retired_utilization_setting_is_ignored_without_changing_broker_flags(tmp_path, monkeypatch):
    config_file = tmp_path / "runtime_config.json"
    config_file.write_text(json.dumps({
        "live_max_capital_utilisation_pct": 80,
        "live_broker_disabled": False,
        "live_shadow_mode": False,
        "trading_paused": False,
    }), encoding="utf-8")
    monkeypatch.setattr("config.runtime_config.RUNTIME_CONFIG_PATH", config_file)

    config = load_runtime_config()
    assert "live_max_capital_utilisation_pct" not in config
    save_runtime_config(config)
    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert "live_max_capital_utilisation_pct" not in saved
    assert saved["live_broker_disabled"] is saved["live_shadow_mode"] is saved["trading_paused"] is False

