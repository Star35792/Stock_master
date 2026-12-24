"""Execution-only sensitivity to exact-day status observations collected after the fact."""

import hashlib
import json
from collections import Counter
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from itertools import batched, chain, groupby

from app.backtest.tradability import AShareTradabilityPolicy, TradabilityCheck
from app.market.price_limit import derive_price_limits
from app.repositories.research_read import WarmResearchReadRepository

Key = tuple[str, date]
_ST = {"st", "star_st"}
STATUS_POLICY = "exact_day_no_st_buys_unknown_blocked_v1"
_CHUNK_SIZE = 1024


def _digest(items) -> str:
    """Hash the same JSON array as before without materializing its full encoding."""
    digest = hashlib.sha256(b"[")
    for index, chunk in enumerate(batched(items, _CHUNK_SIZE, strict=False)):
        if index:
            digest.update(b", ")
        digest.update(json.dumps(chunk, default=str, sort_keys=True)[1:-1].encode())
    digest.update(b"]")
    return digest.hexdigest()


def _read_status(cursor, calendar_keys):
    """Hash all ordered observations, keeping only one status per execution key."""
    status = dict.fromkeys(calendar_keys, "unknown")
    sources = Counter()
    batches = set()

    def observations():
        # Group the stream, not the batches. Two sources for the same day
        # can be on opposite sides of a fetch boundary.
        rows = chain.from_iterable(iter(lambda: cursor.fetchmany(_CHUNK_SIZE), []))
        for key, group in groupby(rows, key=lambda row: row[:2]):
            states = set()
            missing = False
            for row in group:
                _, _, state, source, batch = row
                states.add(state)
                sources[source] += 1
                if batch is not None:
                    batches.add(batch)
                if not source or batch is None:
                    missing = True
                yield row
            if key in status:
                if len(states) > 1:
                    status[key] = "conflict"
                elif not missing:
                    status[key] = next(iter(states))

    fingerprint = _digest(observations())
    return status, {
        "source_rows": dict(sources),
        "source_batches": len(batches),
        "observations_sha256": fingerprint,
    }


def _limits(bar, event, status):
    """Use only paired stored limits or the scenario's historical reference formula."""
    if bar is None:
        return "no_quote", None, None
    if status not in {"normal", *_ST}:
        return "no_eligible_status", None, None
    upper, lower = bar.limit_up, bar.limit_down
    if upper is not None or lower is not None:
        if upper is None or lower is None or not upper > lower > 0:
            return "invalid_stored", None, None
        return "stored_unverified", upper, lower
    reference = bar.pre_close
    if not reference or reference <= 0:
        return "missing_reference", None, None
    if event:
        if event.kind not in {"cash_dividend", "bonus_share", "mixed"}:
            return "unsupported_ex_date", None, None
        reference = ((reference - event.cash_per_share) / (1 + event.extra_shares)).quantize(
            Decimal("0.01"), ROUND_HALF_UP
        )
    upper, lower = derive_price_limits(
        reference, symbol=bar.symbol, security_type=bar.security_type,
        special_treatment_status="ST" if status in _ST else "normal", trade_date=bar.trade_date,
    )
    if upper is None or lower is None or not upper > lower > 0:
        return "missing_rule", None, None
    return ("inferred_ex_date" if event else "inferred_pre_close"), upper, lower


class StatusAudit(AShareTradabilityPolicy):
    """A fixed set of execution checks. The original signals and price marks stay intact."""

    def __init__(self, con, calendar, events, slippage_bps: Decimal, *, stored_quotes=None):
        super().__init__()
        self.slippage = slippage_bps / Decimal(10000)
        keys = sorted((symbol, day) for symbol, days in calendar.items() for day in days)
        if not keys:
            raise ValueError("stock status audit requires a nonempty execution calendar")
        start, end = min(d for _, d in keys), max(d for _, d in keys)
        cursor = con.execute("""
            SELECT symbol,trade_date,status,source_name,batch_id
            FROM control.market.security_status_event
            WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
            ORDER BY ALL
        """, [sorted(calendar), start, end])
        self.status, source_evidence = _read_status(cursor, keys)
        # Take the supplied snapshot before the baseline synthesizes missing limits.
        # Standalone audits can still read an unenriched snapshot directly.
        if stored_quotes is None:
            quotes = WarmResearchReadRepository(con).list_daily_bars(
                start_date=start, end_date=end, adjust_type="none",
                symbols=sorted(calendar), enrich_price_limits=False,
            )
            stored_quotes = {(bar.symbol, bar.trade_date): bar for bar in quotes}
            if len(stored_quotes) != len(quotes):
                raise ValueError("duplicate trusted quote in stock status audit")
        self.bands = {}
        for key in keys:
            symbol, day = key
            state = self.status[key]
            bar = stored_quotes.get(key)
            if bar and state in {"normal", *_ST}:
                treatment = (bar.special_treatment_status or "").strip().lower()
                if bar.is_suspended or (
                    treatment and treatment not in (
                        {"normal", "none"} if state == "normal" else {"st", "*st", "star_st"}
                    )
                ):
                    state = "conflict"
                    self.status[key] = state
            self.bands[key] = _limits(bar, events.get(day, {}).get(symbol), state)
        self.evidence = {
            "security_days": len(keys),
            "states": dict(Counter(self.status.values())),
            "bands": dict(Counter(row[0] for row in self.bands.values())),
            **source_evidence,
            "inputs_sha256": _digest((k, self.status[k], self.bands[k]) for k in keys),
        }

    def check(self, bar) -> TradabilityCheck:
        key = bar.symbol, bar.trade_date
        state = self.status.get(key, "unknown")
        if state not in {"normal", *_ST}:
            return TradabilityCheck(False, False, f"status:{state}")
        if bar.is_suspended:
            return TradabilityCheck(False, False, "status:suspended_or_frozen_mark")
        source, upper, lower = self.bands[key]
        if upper is None or lower is None:
            return TradabilityCheck(False, False, f"limits:{source}")
        if not lower <= bar.open <= upper:
            return TradabilityCheck(False, False, "limits:inconsistent_open")
        buy = state == "normal" and bar.open < upper and bar.open * (1 + self.slippage) <= upper
        sell = bar.open > lower and bar.open * (1 - self.slippage) >= lower
        if not sell:
            reason = "status:st_or_lower_limit" if state in _ST else "limits:lower"
        elif state in _ST:
            reason = "status:st_buy"
        else:
            reason = None if buy else "limits:upper"
        return TradabilityCheck(buy, sell, reason)

    def report(self, bars, baseline, scenario) -> dict:
        quotes = bars if isinstance(bars, dict) else {(b.symbol, b.trade_date): b for b in bars}

        def violations(trades):
            reasons = Counter()
            for trade in trades:
                key = trade.symbol, trade.trade_date
                check = self.check(quotes[key])
                _, upper, lower = self.bands[key]
                if not (check.can_buy if trade.side == "buy" else check.can_sell):
                    reasons[check.reason] += 1
                elif not lower <= trade.fill_price <= upper:
                    reasons["limits:fill_outside_band"] += 1
            return reasons

        if invalid := violations(scenario.trades):
            raise ValueError(f"status audit execution violated constraints: {invalid}")
        return {
            **self.evidence,
            "baseline_restricted_fills": dict(violations(baseline.trades)),
            "blocked_attempts": dict(Counter(
                event.reason for event in scenario.execution_events
                if event.status in {"retry_scheduled", "blocked_final"}
            )),
            "fill_bands": dict(Counter(
                self.bands[t.symbol, t.trade_date][0] for t in scenario.trades
            )),
        }
