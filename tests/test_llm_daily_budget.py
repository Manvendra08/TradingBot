from concurrent.futures import ThreadPoolExecutor

from src.engine.llm_enrichment import reserve_daily_llm_budget


def test_daily_budget_reservations_are_shared_and_atomic(tmp_path, monkeypatch):
    monkeypatch.setattr("src.engine.llm_enrichment._get_llm_daily_budget", lambda: 0.001)
    ledger = tmp_path / "budget.sqlite3"
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: reserve_daily_llm_budget("", 10, ledger_path=ledger), range(20)
        ))
    assert sum(results) == 1
    assert not reserve_daily_llm_budget("", 10, ledger_path=ledger)


def test_budget_unavailable_blocks_provider(tmp_path, monkeypatch):
    monkeypatch.setattr("src.engine.llm_enrichment._get_llm_daily_budget", lambda: 2.0)
    assert not reserve_daily_llm_budget("test", 10, ledger_path=tmp_path / "missing" / "db")
