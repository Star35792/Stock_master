"""Execution-only sensitivity to exact-day status observations collected after the fact."""

import hashlib
import json
from collections import Counter
from copy import copy
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from itertools import batched, chain, groupby

from app.backtest.tradability import AShareTradabilityPolicy, TradabilityCheck
from app.market.price_limit import derive_price_limits
from app.repositories.market.status_lineage import bar_identity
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


def _read_status(cursor, calendar_keys, *, incomplete=None, identities=None):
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
            count = 0
            for row in group:
                count += 1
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
                    if identities is not None and count == 1:
                        identities[key] = source, batch
                elif incomplete is not None:
                    incomplete.add(key)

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
        self.incomplete = set()
        identities = {}
        self.status, source_evidence = _read_status(
            cursor, keys, incomplete=self.incomplete, identities=identities
        )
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
        self.treatment_conflicts = {}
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
                    if not bar.is_suspended:
                        # Enrichment mutates the input bars after this constructor returns.
                        self.treatment_conflicts[key] = (state, copy(bar), identities.get(key))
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

    def with_adjacent_closes(self, quotes, events, sessions):
        """Independent sensitivity. A suspension must never shorten the exchange grid."""
        if not sessions or sessions != sorted(set(sessions)):
            raise ValueError("expected ordered unique exchange sessions")
        previous = dict(zip(sessions[1:], sessions, strict=False))
        scenario = copy(self)
        scenario.bands = self.bands.copy()
        used = []
        for key, (source, _, _) in self.bands.items():
            if source != "missing_reference":
                continue
            symbol, day = key
            prior_key = symbol, previous.get(day)
            prior = quotes.get(prior_key)
            bar = quotes[key]
            # 'missing_reference' was recorded before any baseline enrichment.
            # Never replace a bad reference, a stored band or a frozen mark.
            if (
                bar.pre_close is not None or bar.limit_up is not None or bar.limit_down is not None
                or prior is None or self.status.get(prior_key) not in {"normal", *_ST}
                or prior.is_suspended or prior.quality_status != "trusted" or prior.is_suspect
                or not all(
                    x and x > 0 for x in (prior.open, prior.close, prior.volume, prior.amount)
                )
            ):
                continue
            inferred = copy(bar)
            inferred.pre_close = prior.close
            band = _limits(inferred, events.get(day, {}).get(symbol), self.status[key])
            scenario.bands[key] = band
            used.append((key, prior.trade_date, prior.close))
        scenario.evidence = {
            **self.evidence,
            "bands": dict(Counter(row[0] for row in scenario.bands.values())),
            "adjacent_references": len(used),
            "adjacent_sha256": _digest(used),
            "inputs_sha256": _digest(
                (k, self.status[k], band) for k, band in scenario.bands.items()
            ),
        }
        return scenario

    def with_checked_conflicts(self, checked, quotes, events, sessions):
        """Post-hoc sensitivity on an already frozen adjacent-close policy only."""
        if "adjacent_sha256" not in self.evidence or "reclassified" in self.evidence:
            raise ValueError("expected the original adjacent-close scenario")
        matches = self.treatment_conflicts.keys() & checked.keys()
        if not matches:
            return self
        if not sessions or sessions != sorted(set(sessions)):
            raise ValueError("expected ordered unique exchange sessions")
        previous = dict(zip(sessions[1:], sessions, strict=False))
        trial = copy(self)
        trial.status = self.status.copy()
        trial.bands = self.bands.copy()
        changed = []
        for key in sorted(matches):
            symbol, day = key
            state, stored, identity = self.treatment_conflicts[key]
            decision = checked[key]
            if (
                self.status[key] != "conflict" or decision.event_state != state
                or identity != (decision.event_source, decision.event_batch)
                or bar_identity(stored) != decision.quote
            ):
                raise ValueError("stale conflict evidence")
            prior_key = symbol, previous.get(day)
            prior = quotes.get(prior_key)
            if (
                prior is None or (prior.symbol, prior.trade_date) != prior_key
                or prior.is_suspended is not False or prior.is_suspect is not False
                or prior.quality_status != "trusted"
                or not all(
                    v and v > 0 for v in (prior.open, prior.close, prior.volume, prior.amount)
                )
                or (stored.pre_close is not None and stored.pre_close != prior.close)
            ):
                continue
            # A directly stored reference must agree with the prior trusted mark.
            # A missing one has the same status gate as with_adjacent_closes.
            if self.status.get(prior_key) not in {"normal", *_ST} and (
                stored.pre_close is None or prior_key not in self.treatment_conflicts
            ):
                continue
            bar = copy(stored)
            bar.limit_up = bar.limit_down = bar.special_treatment_status = None
            bar.pre_close = prior.close
            kind, upper, lower = _limits(bar, events.get(day, {}).get(symbol), state)
            if not upper or not lower:
                continue
            trial.status[key] = state
            trial.bands[key] = ("checked_" + kind, upper, lower)
            changed.append((key, state, identity, prior.trade_date, prior.close))
        if not changed:
            return self
        # Do not rerun adjacent-close inference on dates outside this set.
        trial.evidence = {
            **self.evidence,
            "states": dict(Counter(trial.status.values())),
            "bands": dict(Counter(v[0] for v in trial.bands.values())),
            "reclassified": len(changed),
            "reclassified_sha256": _digest(changed),
            "inputs_sha256": _digest((k, trial.status[k], v) for k, v in trial.bands.items()),
        }
        return trial

    def conflict_activity(self, scenario) -> dict:
        """Separate opportunities on the execution calendar from actual order attempts."""
        conflicts = self.treatment_conflicts
        blocks = Counter(
            event.reason for event in scenario.execution_events
            if event.status in {"retry_scheduled", "blocked_final"}
            and (event.symbol, event.trade_date) in conflicts
        )
        fills = Counter(
            trade.side for trade in scenario.trades
            if (trade.symbol, trade.trade_date) in conflicts
        )
        return dict(
            calendar_keys=len(conflicts),
            by_symbol=dict(Counter(symbol for symbol, _ in conflicts)),
            reclassified=self.evidence.get("reclassified", 0),
            blocked_attempts=dict(blocks),
            fills=dict(fills),
        )

    def unknown_targets(self, scenario) -> dict:
        """Group unknown-status attempts by the original target, including sell retries."""
        targets = {}
        causes = Counter()
        for event in scenario.execution_events:
            if (
                event.status not in {"retry_scheduled", "blocked_final"}
                or event.reason != "status:unknown"
            ):
                continue
            key = event.symbol, event.trade_date
            if key not in self.status:
                cause = "outside_calendar"
            elif self.status[key] != "unknown":
                raise ValueError("unknown-status event disagrees with the status snapshot")
            elif key in self.incomplete:
                cause = "incomplete_lineage"
            else:
                cause = "no_observation"
            causes[cause] += 1
            target = targets.setdefault(
                (event.symbol, event.signal_date),
                dict(
                    symbol=event.symbol,
                    signal_date=event.signal_date,
                    side=event.side,
                    attempts=[],
                    outcome="unresolved",
                    ended_on=None,
                    terminal_reason=None,
                ),
            )
            target["attempts"].append(dict(trade_date=event.trade_date, cause=cause))

        def finish(item, outcome, reason=None):
            target = targets.get((item.symbol, item.signal_date))
            if target is None:
                return
            if (
                target["ended_on"] is not None
                or item.trade_date < target["attempts"][-1]["trade_date"]
            ):
                raise ValueError("inconsistent terminal event for an unknown-status target")
            target.update(outcome=outcome, ended_on=item.trade_date, terminal_reason=reason)

        for event in scenario.execution_events:
            if event.status in {"blocked_final", "superseded", "no_longer_needed"}:
                finish(event, event.status, event.reason)
        for trade in scenario.trades:
            finish(trade, "filled")
        return dict(
            attempts=sum(causes.values()),
            causes=dict(causes),
            targets=len(targets),
            symbols=len({k[0] for k in targets}),
            sides=dict(Counter(row["side"] for row in targets.values())),
            outcomes=dict(Counter(row["outcome"] for row in targets.values())),
            details=list(targets.values()),
        )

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
            "baseline_restricted_fills": (
                dict(violations(baseline.trades)) if baseline is not None else None
            ),
            "blocked_attempts": dict(Counter(
                event.reason for event in scenario.execution_events
                if event.status in {"retry_scheduled", "blocked_final"}
            )),
            "fill_bands": dict(Counter(
                self.bands[t.symbol, t.trade_date][0] for t in scenario.trades
            )),
        }
