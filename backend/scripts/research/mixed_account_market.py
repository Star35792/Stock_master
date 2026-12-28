"""Dated, immutable research inputs for main-board and domestic equity fund accounts."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D
from functools import lru_cache
from pathlib import Path

import duckdb

from app.backtest import TargetWeightSignal
from app.backtest.stock_scenario import UnsettledStockAction
from app.market.cash_trading import Auction, CashInstrument
from scripts.research import (
    freeze_main_board_opportunities as frozen,
    industry_etf_checks as checks,
    industry_etf_signals as fund,
    mixed_stock_actions as stocks,
)

ARCHIVE = "20261228-1228-main-board-opps.json"
SHA256 = "2f69bd669c5fe445f910f77e6a0e96f602020c8b5b35d3812df532060db7dee2"
RECEIPTS = "2fcaf3ece7a49d076ea498bb11c05b2d53824bad568bad5082b4e8fba13bfdf1"
VERSION = "mixed_daily_observations_v1"
SAMPLE = 1440
STEP = 60
UNKNOWN = frozen.candidate.UNKNOWN
w, replay, paired = frozen.windows, frozen.replay, frozen.paired
ZERO = D()


def recover(source, days, reference, previous, anchor):
    entries = source["tape"]
    if (
        not source["research_only"] or not source["ex_post"] or source["pit_verified"]
        or source["tradability_verified"] or source["survivorship_bias_resolved"]
        or source["version"] != frozen.VERSION
        or source["calendar_sha256"] != replay.digest(days)
        or source["tape_sha256"] != replay.digest(entries)
        or any(source[k] != anchor[k] for k in (
            "ranks_sha256", "market_sha256", "release", "status_sha256", "catalog_sha256",
        ))
        or len(days) != len(entries) or len(days) != len(previous)
        or len(days) != 2210 or days[-SAMPLE] != date(2021, 1, 18)
        or days[-1] != date(2026, 12, 25)
    ):
        raise ValueError("changed frozen opportunity inputs")
    i = 0
    for label in paired.study.PERIODS:
        part = reference["periods"][label]
        proof = source["reports"][label]
        n = paired.ref.PERIODS[label].sessions
        if (
            proof["sessions"] != n or proof["version"] != frozen.candidate.VERSION
            or proof["factor_version"] != paired.ref.VERSION
            or proof["source_sha256"] != replay.digest(proof["sources"])
            or proof["sources"]["calendar"] != replay.digest(days[i:i+n])
            or proof["sources"]["previous"] != replay.digest(previous[i:i+n])
            or proof["sources"]["catalog"] != paired.ranks.CATALOG
            or any(proof[k] != part[k] for k in ("eligible_sha256", "rated", "removed"))
        ):
            raise ValueError("unverified stock selection sources")
        i += n
    if i != len(days):
        raise ValueError("gaps in stock observations")
    for d, (stamp, rows, ranks), (old, tape) in zip(days, entries, previous, strict=True):
        if (
            stamp != str(d) or old != d
            or [(rows[k][0], rows[k][2]) for k in ranks["old"]] != list(map(tuple, tape))
        ):
            raise ValueError("stock ranking or day has changed")
    return {d: (rows, ranks) for d, (_, rows, ranks) in zip(days, entries, strict=True)}


@dataclass(slots=True)
class History:
    days: list
    store: object
    files: object
    reference: dict
    reports: dict
    tape: dict
    funds: object
    panel: dict
    limits: dict
    proof: dict

    def verify_derived(self):
        entries = [(d, *obs) for d, obs in self.tape.items()]
        if list(self.tape) != self.days or replay.digest(entries) != self.proof["stocks"]:
            raise ValueError("stock tape changed after verification")
        panel, signals = fund.signals(self.funds)
        if (
            self.panel != panel or self.limits != fund.bands(self.funds)
            or self.funds.evidence_sha256 != RECEIPTS
            or signals["signals_sha256"] != checks.SIGNALS
            or signals["price_limits"]["bands_sha256"] != checks.BANDS
        ):
            raise ValueError("fund signal or price limit changed after verification")

    def verify(self):
        if (
            self.days != w.carry.verify_status()
            or self.files != replay.verified_files(self.store, paired.ref.RELEASE)
        ):
            raise ValueError("status, calendar or historical release changed")
        self.verify_derived()


def history(m):
    anchor, _, reference, days, store, files, previous = w.attribution.current()
    source = w.original.risk.read_archive((Path("data/backtests")/ARCHIVE).read_bytes(), SHA256)
    tape = recover(source, days, reference, previous, anchor)
    panel, fp = fund.signals(m)
    limits = fund.bands(m)
    if (
        m.evidence_sha256 != RECEIPTS or list(m.days[-SAMPLE:]) != days[-SAMPLE:]
        or fp["signals_sha256"] != checks.SIGNALS
        or fp["price_limits"]["bands_sha256"] != checks.BANDS
        or fp["price_limits"]["events_outside"] or len(limits) != 19587
    ):
        raise ValueError("different fund inputs or exchange sessions")
    proof = dict(
        version=VERSION, archive=ARCHIVE, archive_sha256=SHA256,
        stocks=source["tape_sha256"], market=source["market_sha256"],
        status=source["status_sha256"], funds=m.sha256, receipts=m.evidence_sha256,
        signals=checks.SIGNALS, bands=checks.BANDS, official_fund_bands=False,
        common_calendar=replay.digest(days[-SAMPLE:]),
    )
    return History(days, store, files, reference, source["reports"], tape, m, panel, limits, proof)


@lru_cache(maxsize=6000)
def asset(symbol):
    if symbol in fund.INDUSTRIES:
        return CashInstrument(symbol, "domestic_equity_etf", fund.MARKET_SHA256)
    return CashInstrument(symbol, "stock", paired.ranks.CATALOG)


@dataclass(slots=True)
class Batch:
    catalog: object
    inputs: object
    policy: object
    facts: object
    funds: object
    limits: dict
    days: list
    proof: dict
    confirmed_halts: frozenset

    def day(self, d):
        return Session(self, d)


class Session:
    """Separate decision-time prices from next-session vetoes. Cache only within one day."""

    def __init__(self, batch, d):
        self.day = d
        self.batch = batch
        self.inputs, self.policy, self.facts = batch.inputs, batch.policy, batch.facts
        self._record, self._limits, self._auctions = {}, {}, {}
        self.industries = self.inputs.industries[d]

    def industry(self, s):
        if s in fund.INDUSTRIES:
            return fund.INDUSTRIES[s]
        return (self.industries.get(s) or "").strip() or UNKNOWN

    def listed(self, s):
        if s in fund.INDUSTRIES:
            return self.batch.funds.listings[s] <= self.day
        return self.batch.catalog.admits(s, self.day)

    def _load(self, s):
        k = s, self.day
        if not self.listed(s):
            raise UnsettledStockAction(f"pending security succession or outside listing {k}")
        if s in fund.INDUSTRIES:
            if k in self.batch.funds.suspended:
                return None, False
            return self.batch.funds.bars[k], True
        if k in self.inputs.suspended_days:
            if k not in self.batch.confirmed_halts:
                raise UnsettledStockAction(f"unverified halt or pending succession {k}")
            return None, False
        bar = self.inputs.quotes.get(k)
        if (
            bar is None or k in self.inputs.marks or bar.is_suspended is not False
            or bar.quality_status != "trusted" or bar.is_suspect
            or (bar.symbol, bar.trade_date) != k or bar.adjust_type != "none"
            or bar.security_type != "stock"
        ):
            raise UnsettledStockAction(f"unverified stock close {k}")
        can_buy = self.batch.catalog.can_add(s, self.day, self.policy.status.get(k))
        return bar, can_buy

    def record(self, s):
        if s not in self._record:
            self._record[s] = self._load(s)
        return self._record[s]

    def mark(self, s, previous=None):
        bar, _ = self.record(s)
        if bar is None:
            if not asset(s).valid_price(previous):
                raise UnsettledStockAction(f"no prior mark for suspension {(s, self.day)}")
            return previous
        if not asset(s).valid_price(bar.close):
            raise UnsettledStockAction(f"invalid close {(s, self.day)}")
        return bar.close

    def reservation(self, s):
        if s not in self._limits:
            bar, allowed = self.record(s)
            if bar is None:
                self._limits[s] = (None, None)
            else:
                rate = D(".05") if self.policy.status.get((s, self.day)) in (
                    "st", "star_st",
                ) else D(".1")
                up, down = asset(s).price_limits(self.mark(s), rate)
                self._limits[s] = (up if allowed else None, down)
        return self._limits[s]

    def _auction(self, s):
        k = s, self.day
        bar, allowed = self.record(s)
        if bar is None:
            return None, "suspended"
        if s in fund.INDUSTRIES:
            up, down = self.batch.limits.get(k, (None, None))
            source = "fund_inferred"
        else:
            source, up, down = self.policy.bands.get(k, ("absent", None, None))
            if self.policy.status.get(k) not in ("normal", "st", "star_st"):
                return None, "unknown_status"
        if up is None or down is None:
            return None, "missing_band"
        return Auction(asset(s), self.day, True, True, allowed, bar.open, up, down), source

    def auction(self, s):
        if s not in self._auctions:
            self._auctions[s] = self._auction(s)
        return self._auctions[s]


def confirmed(con, inputs, ds):
    """A removed execution key can also mean termination. Only explicit halts carry a mark."""
    keys = sorted(k for k in inputs.suspended_days if ds[0] <= k[1] <= ds[-1])
    if not keys:
        return frozenset()
    names, days = zip(*keys, strict=True)
    rows = con.execute("""
        WITH required AS (SELECT unnest(?) AS symbol, unnest(?) AS trade_date)
        SELECT symbol,trade_date
        FROM control.market.security_status_event JOIN required USING(symbol,trade_date)
        GROUP BY symbol,trade_date
        HAVING bool_and(coalesce(status='suspended' AND length(trim(source_name))>0
                                 AND batch_id>0, false))
        ORDER BY ALL
    """, [list(names), list(days)]).fetchall()
    return frozenset(k for k in rows if k not in inputs.quotes and k not in inputs.marks)


def _batch(con, h, pool, ds, previous, extras, distribution):
    symbols = {s for d in ds for s, *_ in h.tape[d][0]} | set(extras)
    signals = [TargetWeightSignal(ds[0], s, ZERO) for s in sorted(symbols)]
    market, policy = w.attribution.small.inputs_for(con, signals, [previous, *ds])
    policy.slippage = ZERO  # Impact is paid separately, without fabricating a new fill price.
    inputs, cash_proof = stocks.prepare(con, market, ds, distribution)
    facts = w.suspended.sources(con, inputs, ds)
    halts = confirmed(con, inputs, ds)
    if any(
        not pool.can_add(s, d, policy.status.get((s, d)))
        or ((inputs.industries[d].get(s) or "").strip() or UNKNOWN) != label
        for d in ds for s, label, *_ in h.tape[d][0]
    ):
        raise ValueError("different execution-day status or industry for a candidate")
    proof = dict(
        start=ds[0], end=ds[-1], sessions=len(ds), symbols=len(symbols),
        stock_universe=replay.digest(sorted(symbols)), quote_days=len(inputs.quotes),
        cash=cash_proof, suspension=facts.sha256, confirmed_halts=replay.digest(sorted(halts)),
    )
    return Batch(pool, inputs, policy, facts, h.funds, h.limits, ds, proof, halts)


def batches(h, carried, *, start, distribution=None, extra_stocks=None):
    """Stream bounded blocks including the preceding reference close and all open orders."""
    ref, scope = paired.ref, paired.ranks.scope
    if start not in h.days[-SAMPLE:]:
        raise ValueError("outside common sample")
    for label in paired.study.PERIODS:
        period = ref.PERIODS[label]
        if period.end < start:
            continue
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "2GB", "max_temp_directory_size": "0B",
        }) as con:
            replay.prepare_market(con, h.store, ref.RELEASE, period.history, period.end)
            pool = scope.catalog(con)
            control = replay.control_digest(con, period.history, period.end)
            full = ref.period_days(con, period)[ref.TRAIN:]
            scope.verify_days(con, full)
            proof = h.reports[label]["sources"]
            if (
                pool.sha256 != paired.ranks.CATALOG
                or control != h.reference["periods"][label]["control_sha256"]
                or replay.digest(full) != proof["calendar"]
                or frozen.candidate._industries(con, full)[2] != proof["industries"]
                or frozen.candidate._dividends(con, full, pool)[1] != proof["actions"]
            ):
                raise ValueError("history, listing, industry or distribution changed")
            lo, end = h.days.index(max(start, period.start)), h.days.index(period.end)+1
            for i in range(lo, end, STEP):
                ds = h.days[i:min(i+STEP, end)]
                symbols = carried()
                if extra_stocks is not None:
                    # Expand only this batch's input set. Never add future candidates to a decision.
                    symbols = symbols.union(
                        p.symbol for d in ds for queue in extra_stocks[d].values() for p in queue
                    )
                yield _batch(con, h, pool, ds, h.days[i-1], symbols, distribution)
            if (
                replay.control_digest(con, period.history, period.end) != control
                or scope.catalog(con).sha256 != pool.sha256
            ):
                raise ValueError("market changed during account replay")
