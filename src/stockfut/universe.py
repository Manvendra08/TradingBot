"""Stock Futures Universe & Hygiene Engine.
Implements Section 3.1 of design:
- Excludes banned stocks, MWPL > 80%, events within 7 sessions.
- Contract choice: nearest expiry with enough sessions left for entry.
- Sizing check: minimum lots at 2.0x ATR must fit the risk cap.
- Liquidity checks: minimum OI value and maximum spread.
Fail-closed on fetch errors.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from config.stockfut_loader import get_stockfut_risk_budget_fraction, load_stockfut_config
from src.fetchers.kite_fetcher import KiteDataClient, get_kite_data_client
from src.fetchers.nse_eod_fetcher import fetch_ban_list, fetch_mwpl, fetch_events, FetchError

log = logging.getLogger("stockfut.universe")


@dataclass
class Contract:
    symbol: str
    tradingsymbol: str
    expiry: str
    lot_size: int
    sessions_to_expiry: int
    token: int = 0


def count_trading_sessions(start_date: date, end_date: date) -> int:
    """Count NSE sessions between start_date and end_date (inclusive of end_date)."""
    from config.holidays import get_nse_holidays

    if start_date >= end_date:
        return 0
    holidays = get_nse_holidays()
    cur = start_date + timedelta(days=1)
    sessions = 0
    while cur <= end_date:
        if cur.weekday() < 5 and cur not in holidays:
            sessions += 1
        cur += timedelta(days=1)
    return sessions


def next_trading_session(ref_date: date) -> date:
    """Return the first NSE trading session strictly after ref_date."""
    from config.holidays import get_nse_holidays

    holidays = get_nse_holidays()
    cur = ref_date + timedelta(days=1)
    for _ in range(15):
        if cur.weekday() < 5 and cur not in holidays:
            return cur
        cur += timedelta(days=1)
    return ref_date + timedelta(days=1)


def parse_date(d: str | date | datetime) -> date:
    """Parse string or date-like into a pure date object."""
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    s = str(d).strip().split("T")[0]
    return datetime.strptime(s, "%Y-%m-%d").date()


class UniverseBuilder:
    """Builds the daily tradable stock futures universe with strict hygiene gates."""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None, kite_client: Optional[KiteDataClient] = None):
        self.cfg = cfg or load_stockfut_config()
        self.kite_client = kite_client or get_kite_data_client()

    def build_universe(
        self,
        asof: date,
        capital: Optional[float] = None,
        ban_list: Optional[Set[str]] = None,
        mwpl_dict: Optional[Dict[str, float]] = None,
        events_dict: Optional[Dict[str, List[str]]] = None,
        atr_map: Optional[Dict[str, float]] = None,
        futures_quotes_map: Optional[Dict[str, Dict[str, Any]]] = None,
        check_spread: bool = True,
        drop_reasons: Optional[Dict[str, str]] = None,
    ) -> List[Contract]:
        """
        Build the list of eligible stock futures contracts for the trade date.
        Fails closed on fetch errors.
        """
        cap = float(capital if capital is not None else self.cfg.get("capital_reference", 5000000.0))
        if cap <= 0:
            log.warning("Invalid equity; skipping STOCKFUT universe")
            return []
        budget_fraction = get_stockfut_risk_budget_fraction(self.cfg)
        max_risk_mult = float(self.cfg.get("max_risk_multiplier", 1.25))
        hard_risk_cap = cap * budget_fraction * max_risk_mult
        min_sessions_near = int(self.cfg.get("min_sessions_to_expiry_near", 1))
        min_lots = int(self.cfg.get("min_lots", 2))
        mwpl_max = float(self.cfg.get("mwpl_max_pct", 80.0))
        events_blackout = int(self.cfg.get("events_blackout_sessions", 7))
        min_oi_value_cr = float(self.cfg.get("min_oi_value_cr", 50.0))
        max_spread_pct = float(
            self.cfg.get("universe_max_spread_pct", self.cfg.get("max_spread_pct", 0.15))
        )

        # 1. Fetch hygiene lists if not injected
        try:
            if ban_list is None:
                ban_list = fetch_ban_list(require_current=True)
            if mwpl_dict is None:
                mwpl_dict = fetch_mwpl(require_current=True)
            if events_dict is None:
                events_dict = fetch_events(days=events_blackout, require_current=True)
        except Exception as exc:
            log.warning("Hygiene fetch error (%s); skipping STOCKFUT universe", exc)
            return []

        # 2. Fetch all stock futures from instrument master
        all_contracts = self.kite_client.list_stock_futures()
        if not all_contracts:
            log.warning("No stock futures found in Kite instrument master")
            return []

        # Group by underlying symbol
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for c in all_contracts:
            grouped.setdefault(c["symbol"], []).append(c)

        universe: List[Contract] = []
        whitelist = {symbol.upper() for symbol in self.cfg.get("whitelist", [])}

        for symbol, contracts in grouped.items():
            sym_upper = symbol.upper()
            if whitelist and sym_upper not in whitelist:
                if drop_reasons is not None:
                    drop_reasons[sym_upper] = "OUTSIDE_WHITELIST"
                continue

            # Gate A: Ban List
            if sym_upper in ban_list:
                log.debug("[%s] Excluded: IN_BAN_LIST", sym_upper)
                if drop_reasons is not None:
                    drop_reasons[sym_upper] = "IN_BAN_LIST"
                continue

            # Gate B: MWPL > 80%
            mwpl = mwpl_dict.get(sym_upper, 0.0)
            if mwpl > mwpl_max:
                log.debug("[%s] Excluded: MWPL_BREACH (%.1f%% > %.1f%%)", sym_upper, mwpl, mwpl_max)
                if drop_reasons is not None:
                    drop_reasons[sym_upper] = f"MWPL_BREACH({mwpl:.1f}%)"
                continue

            # Gate C: Corporate action / Results / Split within blackout sessions
            if sym_upper in events_dict and events_dict[sym_upper]:
                log.debug("[%s] Excluded: EVENT_BLACKOUT (%s)", sym_upper, events_dict[sym_upper])
                if drop_reasons is not None:
                    drop_reasons[sym_upper] = "EVENT_BLACKOUT"
                continue

            # Sort unexpired contracts by expiry
            active_contracts: List[Tuple[date, Dict[str, Any]]] = []
            for c in contracts:
                try:
                    exp_d = parse_date(c["expiry"])
                    if exp_d >= asof:
                        active_contracts.append((exp_d, c))
                except Exception:
                    continue

            if not active_contracts:
                log.debug("[%s] Excluded: NO_UNEXPIRED_CONTRACT", sym_upper)
                if drop_reasons is not None:
                    drop_reasons[sym_upper] = "NO_UNEXPIRED_CONTRACT"
                continue

            active_contracts.sort(key=lambda x: x[0])

            # Contract selection: Near (current) month only if at next-session entry it still
            # has >= min_sessions_near left; otherwise roll directly to Next Month contract.
            entry_date = next_trading_session(asof)
            chosen_contract: Optional[Dict[str, Any]] = None
            chosen_sessions = 0

            eligible = next(
                (
                    (exp_d, c)
                    for exp_d, c in active_contracts
                    if (
                        exp_d >= entry_date
                        if min_sessions_near <= 0
                        else (exp_d > entry_date and count_trading_sessions(entry_date, exp_d) >= min_sessions_near)
                    )
                ),
                None,
            )
            if eligible is not None:
                chosen_exp, chosen_contract = eligible
                chosen_sessions = count_trading_sessions(asof, chosen_exp)
            elif len(active_contracts) > 1:
                next_expiry_date, next_contract = active_contracts[1]
                chosen_contract = next_contract
                chosen_sessions = count_trading_sessions(asof, next_expiry_date)
            else:
                near_expiry_date, near_contract = active_contracts[0]
                chosen_contract = near_contract
                chosen_sessions = count_trading_sessions(asof, near_expiry_date)

            if not chosen_contract:
                log.debug("[%s] Excluded: NO_ELIGIBLE_EXPIRY", sym_upper)
                if drop_reasons is not None:
                    drop_reasons[sym_upper] = "NO_ELIGIBLE_EXPIRY"
                continue

            # Gate D: Minimum lots at 2.0x ATR must fit the risk cap.
            lot_size = chosen_contract["lot_size"]
            if atr_map and sym_upper in atr_map:
                daily_atr = atr_map[sym_upper]
                if daily_atr > 0:
                    max_stop_dist = 2.0 * daily_atr
                    min_size_risk = min_lots * max_stop_dist * lot_size
                    if min_size_risk > hard_risk_cap:
                        log.debug(
                            "[%s] Excluded: UNSIZABLE_MIN_LOTS (Risk: ₹%.0f > Hard Cap: ₹%.0f)",
                            sym_upper, min_size_risk, hard_risk_cap,
                        )
                        if drop_reasons is not None:
                            drop_reasons[sym_upper] = "UNSIZABLE_MIN_LOTS"
                        continue

            # Gate E: Liquidity Checks (OI value >= 50 Cr, spread <= max_spread_pct during market hours)
            if futures_quotes_map and chosen_contract["tradingsymbol"] in futures_quotes_map:
                q = futures_quotes_map[chosen_contract["tradingsymbol"]]
                ltp = float(q.get("price") or 0.0)
                oi = int(q.get("oi") or 0)
                raw_bid = q.get("bid")
                raw_ask = q.get("ask")
                bid = float(raw_bid) if raw_bid is not None else 0.0
                ask = float(raw_ask) if raw_ask is not None else 0.0

                if ltp > 0:
                    oi_value_cr = (oi * ltp) / 10000000.0  # 1 Cr = 10^7
                    if oi_value_cr < min_oi_value_cr:
                        log.debug("[%s] Excluded: LOW_OI_VALUE (₹%.1f Cr < ₹%.1f Cr)", sym_upper, oi_value_cr, min_oi_value_cr)
                        if drop_reasons is not None:
                            drop_reasons[sym_upper] = f"LOW_OI_VALUE({oi_value_cr:.1f}Cr)"
                        continue

                    if check_spread:
                        if bid <= 0 or ask <= 0 or ask < bid:
                            if drop_reasons is not None:
                                drop_reasons[sym_upper] = "MISSING_DEPTH"
                            continue
                        spread_pct = ((ask - bid) / ltp) * 100.0
                        if spread_pct > max_spread_pct:
                            log.debug("[%s] Excluded: WIDE_SPREAD (%.3f%% > %.3f%%)", sym_upper, spread_pct, max_spread_pct)
                            if drop_reasons is not None:
                                drop_reasons[sym_upper] = f"WIDE_SPREAD({spread_pct:.3f}%)"
                            continue

            universe.append(
                Contract(
                    symbol=sym_upper,
                    tradingsymbol=chosen_contract["tradingsymbol"],
                    expiry=str(chosen_contract["expiry"]),
                    lot_size=lot_size,
                    sessions_to_expiry=chosen_sessions,
                    token=chosen_contract.get("token", chosen_contract.get("instrument_token", 0)),
                )
            )

        return universe


# Module helper
def build_universe(asof: date, capital: float, **kwargs) -> List[Contract]:
    builder = UniverseBuilder()
    return builder.build_universe(asof=asof, capital=capital, **kwargs)
