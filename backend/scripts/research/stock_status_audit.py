"""Execution-only sensitivity to exact-day status observations collected after the fact."""

import hashlib
import json
from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping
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
#: Version of the board-limit derivation rules (app.market.price_limit). Every
#: scenario evidence carries it so inferred bands can be traced to a rule set.
BAND_RULE_VERSION = "a_share_price_band_v2"
#: Scenario tags. The strict policy above stays frozen; research scenarios that
#: relax it are separately versioned and never relabel the strict bands.
ADJACENT_SCENARIO_VERSION = "adjacent_close_reference_v1"
TIERED_STATUS_POLICY = "tiered_provisional_status_v1"
_PROVISIONAL_NORMAL = "provisional_normal"
_PROVISIONAL_ST = "provisional_st"
_PROVISIONAL_TO_STATE = {_PROVISIONAL_NORMAL: "normal", _PROVISIONAL_ST: "st"}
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


def _read_status(cursor, calendar_keys, *, incomplete=None, identities=None, history=None):
    """Hash all ordered observations, keeping only one status per execution key.

    ``history`` (optional) collects per-symbol ``(trade_date, resolved_state)``
    observations in date order, including keys outside the execution calendar.
    It is additive evidence for the tiered scenario and never changes the
    resolved status map or the observation digest.
    """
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
            resolved = "conflict" if len(states) > 1 else next(iter(states))
            if history is not None:
                # Same usability rule as the status map: incomplete lineage is
                # not evidence, so the tiered lookback must not trust it.
                usable = "unknown" if missing else resolved
                history.setdefault(key[0], []).append((key[1], usable))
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
    status = _PROVISIONAL_TO_STATE.get(status, status)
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
        self.status_history: dict[str, list[tuple[date, str]]] = {}
        self.status, source_evidence = _read_status(
            cursor, keys, incomplete=self.incomplete, identities=identities,
            history=self.status_history,
        )
        self.adjacent_keys: frozenset[Key] = frozenset()
        self.provisional_keys: frozenset[Key] = frozenset()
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
        # Only these keys carry a band that was really stored; every other
        # limit seen later was synthesized by enrichment and must be re-derived.
        self.stored_limit_keys: frozenset[Key] = frozenset(
            key for key in keys
            if (bar := stored_quotes.get(key)) is not None
            and (bar.limit_up is not None or bar.limit_down is not None)
        )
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
            "band_rule_version": BAND_RULE_VERSION,
            **source_evidence,
            "inputs_sha256": _digest((k, self.status[k], self.bands[k]) for k in keys),
        }

    def check(self, bar) -> TradabilityCheck:
        key = bar.symbol, bar.trade_date
        state = self.status.get(key, "unknown")
        # Provisional states only exist in the tiered research scenario; the
        # strict policy never assigns them, so its decisions stay unchanged.
        state = _PROVISIONAL_TO_STATE.get(state, state)
        if state not in {"normal", *_ST}:
            return TradabilityCheck(False, False, f"status:{self.status.get(key, 'unknown')}")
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
        scenario.adjacent_keys = frozenset(key for key, _, _ in used)
        scenario.evidence = {
            **self.evidence,
            "scenario_policy": ADJACENT_SCENARIO_VERSION,
            "bands": dict(Counter(row[0] for row in scenario.bands.values())),
            "adjacent_references": len(used),
            "adjacent_sha256": _digest(used),
            "inputs_sha256": _digest(
                (k, self.status[k], band) for k, band in scenario.bands.items()
            ),
        }
        return scenario

    def with_tiered_status(self, quotes, events, sessions, *, max_lookback_sessions=10):
        """Tiered research scenario on top of the adjacent-close band policy.

        Review A2: "unknown status -> never trade" is replaced by a graded rule
        for keys with no exact-day observation:

        * a genuinely suspended mark (``is_suspended``) always stays blocked;
        * the most recent prior status observation within
          ``max_lookback_sessions`` exchange sessions may provisionally carry
          forward: normal -> ``provisional_normal`` (tradable with the inferred
          band), ST -> ``provisional_st`` (sells only, no buys);
        * a prior suspended / conflict / unknown observation, a same-day
          observation with incomplete lineage, a same-day bar treatment mark
          that contradicts the carried state, an untrusted / suspended /
          contradicting bar on any session between the observation and the
          execution day, or a missing / untrusted bar all stay blocked
          (fail-closed);
        * every provisional band is labelled ``provisional_<kind>`` and the
          reclassification is hashed, so fills remain attributable.

        This is still an execution-only research sensitivity: the status
        observations were collected after the fact, so it does not prove
        point-in-time tradability (``tradability_verified`` stays false).
        """
        if "adjacent_sha256" not in self.evidence:
            raise ValueError("expected the adjacent-close scenario before tiered status")
        if not sessions or sessions != sorted(set(sessions)):
            raise ValueError("expected ordered unique exchange sessions")
        if max_lookback_sessions < 1:
            raise ValueError("max_lookback_sessions must be >= 1")
        previous = dict(zip(sessions[1:], sessions, strict=False))
        session_index = {day: index for index, day in enumerate(sessions)}
        trial = copy(self)
        trial.status = self.status.copy()
        trial.bands = self.bands.copy()
        changed = []
        for key in sorted(self.status):
            if self.status[key] != "unknown":
                continue
            symbol, day = key
            bar = quotes.get(key)
            if (
                bar is None or bar.is_suspended or bar.is_suspect
                or bar.quality_status != "trusted"
            ):
                continue
            index = session_index.get(day)
            if index is None:
                continue
            prior = None
            for obs_date, obs_state in reversed(self.status_history.get(symbol, [])):
                if obs_date > day:
                    continue
                if obs_date == day:
                    # A same-day observation exists but resolved to no usable
                    # state (incomplete lineage / conflict). Older evidence
                    # must not stand in for it.
                    prior = None
                    break
                position = bisect_right(sessions, obs_date) - 1
                if position < 0 or index - position > max_lookback_sessions:
                    break
                prior = (obs_date, obs_state)
                break
            if prior is None:
                continue
            obs_date, obs_state = prior
            if obs_state == "normal":
                provisional = _PROVISIONAL_NORMAL
            elif obs_state in _ST:
                provisional = _PROVISIONAL_ST
            else:
                # suspended / conflict / unknown / delisted carry no privilege.
                continue
            treatment = (bar.special_treatment_status or "").strip().lower()
            allowed = (
                {"normal", "none"} if provisional == _PROVISIONAL_NORMAL
                else {"st", "*st", "star_st"}
            )
            if treatment and treatment not in allowed:
                continue
            # Every session between the observation and the execution day must
            # itself be a trusted, traded bar whose treatment mark agrees with
            # the carried state; a suspension (bar absent or flagged) or a
            # contradicting mark in between means the status may have changed.
            gap_clear = True
            for session in sessions[bisect_right(sessions, obs_date):index]:
                mid = quotes.get((symbol, session))
                if (
                    mid is None or mid.is_suspended or mid.is_suspect
                    or mid.quality_status != "trusted"
                    or ((mid.special_treatment_status or "").strip().lower() not in {"", *allowed})
                ):
                    gap_clear = False
                    break
            if not gap_clear:
                continue
            reference_bar = bar
            reference = "own_pre_close"
            if key not in self.stored_limit_keys and (
                bar.limit_up is not None or bar.limit_down is not None
            ):
                # Baseline enrichment synthesized a band from the bar's own
                # (possibly empty) treatment mark. The carried state, not the
                # mark, decides the rule, so re-derive from the reference price.
                reference_bar = copy(bar)
                reference_bar.limit_up = reference_bar.limit_down = None
            if bar.pre_close is None or bar.pre_close <= 0:
                prior_key = symbol, previous.get(day)
                prior_bar = quotes.get(prior_key)
                if (
                    prior_bar is None
                    or trial.status.get(prior_key) not in {
                        "normal", *_ST, _PROVISIONAL_NORMAL, _PROVISIONAL_ST,
                    }
                    or prior_bar.is_suspended or prior_bar.is_suspect
                    or prior_bar.quality_status != "trusted"
                    or not all(
                        x and x > 0 for x in (
                            prior_bar.open, prior_bar.close, prior_bar.volume, prior_bar.amount,
                        )
                    )
                ):
                    continue
                reference_bar = copy(bar)
                reference_bar.pre_close = prior_bar.close
                reference = "prior_close"
            kind, upper, lower = _limits(
                reference_bar, events.get(day, {}).get(symbol), provisional
            )
            if upper is None or lower is None or not upper > lower > 0:
                continue
            trial.status[key] = provisional
            trial.bands[key] = ("provisional_" + kind, upper, lower)
            changed.append((key, obs_date, obs_state, kind, reference))
        if not changed:
            return self
        trial.provisional_keys = frozenset(key for key, *_ in changed)
        trial.evidence = {
            **self.evidence,
            "scenario_policy": TIERED_STATUS_POLICY,
            "states": dict(Counter(trial.status.values())),
            "bands": dict(Counter(row[0] for row in trial.bands.values())),
            "provisional": len(changed),
            "provisional_lookback_sessions": max_lookback_sessions,
            "provisional_sha256": _digest(changed),
            "inputs_sha256": _digest(
                (k, trial.status[k], band) for k, band in trial.bands.items()
            ),
        }
        return trial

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
        quotes = (
            bars if isinstance(bars, Mapping) else {(b.symbol, b.trade_date): b for b in bars}
        )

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

        def origin(key):
            if key in self.provisional_keys:
                return "provisional_status"
            if key in self.adjacent_keys:
                return "adjacent_close"
            return "stored_or_own_reference"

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
            "fill_band_origins": dict(Counter(
                origin((t.symbol, t.trade_date)) for t in scenario.trades
            )),
        }
