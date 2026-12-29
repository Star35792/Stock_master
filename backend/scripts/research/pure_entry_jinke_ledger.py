"""Evidence and an isolated, ex-post entitlement for one ordinary shareholder event."""

from dataclasses import asdict
from datetime import date
from decimal import Decimal as D

import duckdb

from app.backtest.stock_scenario import ExDateEvent
from scripts.ingest import collect_jinke_restructuring as issuer
from scripts.research import mixed_account_market as venue

stocks, digest = venue.stocks, venue.replay.digest
SYMBOL = "000656.SZ"
PRIOR, RECORD, EX = (date(2025, 9, n) for n in (10, 11, 12))
BLOCK = f"unsupported held action for {SYMBOL} on {EX}"
EVENT = ExDateEvent(D(), D(), "rights_issue")
BRIDGE = "cf62e30b92f9d5d6a5d14de3e7315ee8a247216086de0980f8a61395088b68d2"
ACTION = "c8e86d26de7980e505d5d3500980ed5219e5379c6d3d7e10b633c9cf980edc70"
STATUS = "ef86c4f3ef88307eaaa7082c7f94e05569e93a61dbf190584f66edd4555c40e3"
NOTICE = "db5fe17719b7efb37e5d392420fc4ded557810d2f15d3ed5593dbb1688299f7b"
BARS = {
    PRIOR: (D("1.43"), D("1.48"), D("1.41"), D("1.45")),
    EX: (D("1.46"), D("1.47"), D("1.40"), D("1.41")),
}
BANDS = {
    PRIOR: ("inferred_pre_close", D("1.50"), D("1.36")),
    EX: ("missing_reference", None, None),
}


def _market():
    return dict(
        bridge_sha256=BRIDGE, symbol=SYMBOL, action_id=52181, action_sha256=ACTION,
        status_sha256=STATUS, status_ids=list(range(923449, 923454)), halt_batch=20206,
        start="2025-09-09", end="2025-09-15", halt=str(RECORD),
        event={k: str(v) if isinstance(v, D) else v for k, v in asdict(EVENT).items()},
        quotes=[dict(
            day=str(d), status="st", ohlc=list(map(str, BARS[d])), pre_close=None,
            band=[str(v) if v is not None else None for v in BANDS[d]],
        ) for d in (PRIOR, EX)],
    )


def market_proof(h):
    """Read under the caller's market lock. Bind the full market rows, including nulls."""
    ref = venue.paired.ref
    part = ref.PERIODS["bridge"]
    expected = _market()
    args = [SYMBOL, expected["start"], expected["end"]]
    with duckdb.connect(config={
        "threads": 1, "memory_limit": "500MB", "max_temp_directory_size": "0B",
    }) as con:
        venue.replay.prepare_market(con, h.store, ref.RELEASE, part.history, part.end)
        if (
            h.reference["periods"]["bridge"]["control_sha256"] != BRIDGE
            or venue.replay.control_digest(con, part.history, part.end) != BRIDGE
        ):
            raise ValueError("unmatched bridge reference for Jinke")
        for table, day, scope in (
            ("corporate_action", "ex_date", ACTION),
            ("security_status_event", "trade_date", STATUS),
        ):
            result = con.execute(
                f"SELECT * FROM control.market.{table} WHERE symbol=? "
                f"AND {day} BETWEEN ? AND ? ORDER BY {day},id", args,
            )
            columns = [col[0] for col in result.description]
            rows = [dict(zip(columns, row, strict=True)) for row in result.fetchall()]
            if digest(rows) != scope:
                raise ValueError(f"changed Jinke {table} evidence")
    return expected


def bind(proof, market):
    """Offline check. The sealed issuer observations never enter a candidate menu."""
    issuer.validate(proof)
    if (
        issuer.PROOF_SHA256 != NOTICE or digest(market) != digest(_market())
        or proof["symbol"] != SYMBOL or proof["strategy_input"] is not False
        or proof["execution"]["reference_adjusted"] is not False
        or proof["execution"]["prior_close"] != "1.45"
        or proof["execution"]["record_suspended"] is not True
        or proof["execution"]["manager_registered_shares"] != 5_294_365_816
    ):
        raise ValueError("unverified Jinke registration or market")
    for notice in (proof["plan"], proof["execution"]):
        if (
            notice["record_date"] != str(RECORD) or notice["resume_date"] != str(EX)
            or notice["original_holder_new_shares"] != 0
            or notice["cash_distribution_declared"] is not False
            or notice["holder_cash_per_share"] is not None
            or notice["holder_tax_per_share"] is not None
        ):
            raise ValueError("unreviewed Jinke entitlement")
    return digest([NOTICE, market])


def _event(inputs):
    e = inputs.events.get(EX, {}).get(SYMBOL)
    if (
        e != EVENT or e.share_components_checked is not False
        or not all(isinstance(n, D) and n.is_finite() for n in (e.cash_per_share, e.extra_shares))
    ):
        raise ValueError("changed Jinke action projection")


def observe(market):
    """Check the actual bar used by the account at that close, never at an earlier signal."""
    day, inputs = market.day, market.inputs
    key = SYMBOL, day
    if not market.listed(SYMBOL) or key in inputs.marks:
        raise ValueError("changed Jinke listing or mark")
    if day == EX:
        _event(inputs)
    elif SYMBOL in inputs.events.get(day, {}):
        raise ValueError("unexpected Jinke action before resumption")
    if day == RECORD:
        if (
            key not in inputs.suspended_days or key not in market.batch.confirmed_halts
            or key in inputs.quotes or day in inputs.calendar[SYMBOL]
            or market.record(SYMBOL) != (None, False)
        ):
            raise ValueError("unconfirmed Jinke registration halt")
        return
    if (
        not stocks._quoted(inputs, key) or key in market.batch.confirmed_halts
        or day not in inputs.calendar[SYMBOL] or market.policy.status.get(key) != "st"
        or market.policy.bands.get(key) != BANDS[day]
    ):
        raise ValueError("unverified Jinke risk status, bands or quote")
    bar, allowed = market.record(SYMBOL)
    prices = bar.open, bar.high, bar.low, bar.close
    if (
        allowed or bar is not inputs.quotes[key] or bar.pre_close is not None
        or not (bar.source_name or "").strip() or prices != BARS[day]
        or any(not isinstance(v, D) or not v.is_finite() for v in prices)
    ):
        raise ValueError("changed unadjusted Jinke prices or permission")


def balance(book):
    qty = book.holdings.get(SYMBOL)
    lots = book.stocks.tax.lots.get(SYMBOL, ())
    if (
        type(qty) is not int or qty <= 0 or qty != book.stocks.tax.positions.get(SYMBOL)
        or SYMBOL in book.stocks._pending or not lots
        or sum(lot.quantity for lot in lots) != qty
    ):
        raise ValueError("unverified Jinke inventory or unsettled claim")
    return qty, digest([asdict(lot) for lot in lots])


def usage(binding, held, lots_sha256):
    """Cash and tax are ledger effects. The issuer did not declare numeric tax terms."""
    if type(held) is not int or held <= 0:
        raise ValueError("missing positive Jinke holding")
    return dict(
        kind="verified_zero_holder_allocation", symbol=SYMBOL, day=str(EX),
        prior=str(PRIOR), record_date=str(RECORD), held=held, after=held,
        lots_sha256=lots_sha256, added=0, cash_effect="0", tax_effect="0",
        mark_prior="1.45", mark_record="1.45", mark_ex="1.41",
        mark_change=str(held*(BARS[EX][-1]-BARS[PRIOR][-1])),
        action_id=52181, evidence_sha256=binding, veto_dates=[str(RECORD), str(EX)],
    )


class _Ledger(stocks.Ledger):
    """Filter only the private settlement subset. Preserve the normal execution veto."""

    def __init__(self, supplemental, binding):
        super().__init__(supplemental=supplemental)
        self.binding, self.registered, self.used = binding, None, None

    def open(self, day, holdings, inputs, facts):
        blocked = super().open(day, holdings, inputs, facts)
        if day in (RECORD, EX) and SYMBOL not in blocked:
            raise ValueError("missing Jinke trading veto")
        return blocked

    def _apply(self, day, positions, events, inputs, facts):
        if day != EX or SYMBOL not in events:
            return super()._apply(day, positions, events, inputs, facts)
        _event(inputs)
        if (
            self.used or not self.registered or events[SYMBOL] != EVENT or SYMBOL in self._pending
            or self._days[-2:] != [PRIOR, RECORD] or positions[SYMBOL] != self.registered[0]
            or self.tax.positions.get(SYMBOL) != self.registered[0]
        ):
            raise ValueError("missing, changed or repeated Jinke record balance")
        other = {s: event for s, event in events.items() if s != SYMBOL}
        result = super()._apply(day, positions, other, inputs, facts)
        self.used = usage(self.binding, *self.registered)
        self._actions.append(self.used)
        return result
