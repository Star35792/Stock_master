"""Recalculate two frozen buy-price scenarios from issuer disclosures."""

from __future__ import annotations

import argparse
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_condition_valuation import (
    SIGNAL_DAY,
    _receipt,
    earliest_band_touch,
)
from scripts.research.audit_stock_valuation_coverage import audit as vendor_audit
from scripts.research.challenge_conditional_fill_paths import VALID_OPENS
from scripts.research.challenge_conditional_portfolio_drawdown import CENT
from scripts.research.freeze_stock_condition_candidates import SHANGHAI

D = Decimal
ENERGY = "000027.SZ"
RAIL = "601333.SH"
PERIODS = ("2025-09-30", "2025-12-31", "2026-09-30")
RECEIPTS = {ENERGY: (11678, 11679, 11680), RAIL: (11681, 11682, 11683, 11685, 11684)}


def _filing_inputs(db: duckdb.DuckDBPyConnection, symbol: str, cutoff: datetime) -> list[dict]:
    periods = PERIODS if symbol == ENERGY else (*PERIODS, "2026-09-30", "2026-11-09")
    output = []
    for receipt_id, period in zip(RECEIPTS[symbol], periods, strict=True):
        receipt = _receipt(db, receipt_id, dataset="stock_condition_valuation_filing_audit",
                           source="issuer_disclosure", as_of=cutoff)
        if receipt is None:
            return []
        payload, _, ready = receipt
        if (payload["symbol"] != symbol or payload["period_or_event"] != period
                or not date.fromisoformat(period)
                < date.fromisoformat(payload["public_disclosure_date"]) <= SIGNAL_DAY
                or payload["manual_transcription"]["unit"] != "CNY"):
            raise ValueError(f"issuer filing {receipt_id} has unexpected identity")
        output.append({"id": receipt_id, "ready": ready, "url": payload["source_url"],
                       "fields": payload["manual_transcription"]})
    return output


def _nearest_rounding_interval(eps: Decimal) -> tuple[Decimal, Decimal]:
    if not eps.is_finite():
        raise ValueError("reported EPS must be finite")
    half = D(1).scaleb(eps.as_tuple().exponent) / 2
    return eps - half, eps + half


def energy_eps(prior: dict, annual: dict, current: dict) -> dict:
    shares = D(annual["weighted_shares"])
    if (shares <= 0 or D(prior["shares"]) != shares or D(current["shares"]) != shares
            or D(prior["treasury"]) or D(current["treasury"])):
        raise ValueError("the per-share bridge requires an unchanged ordinary share base")
    prior_low, prior_high = _nearest_rounding_interval(D(prior["basic_eps"]))
    current_low, current_high = _nearest_rounding_interval(D(current["basic_eps"]))
    year_eps = D(annual["ordinary_profit"]) / shares
    ttm = (year_eps + current_low - prior_high, year_eps + current_high - prior_low)
    # Keep the annual ordinary profit exact. Strip the reported quarterly nonrecurring delta
    # using the same common-share base and the same other-equity allocation in both measures.
    quarterly_nonrecurring = (D(current["parent_profit"]) - D(current["parent_recurring"])
                              - D(prior["parent_profit"]) + D(prior["parent_recurring"])) / shares
    deduction = ((D(annual["ordinary_profit"]) - D(annual["ordinary_recurring"])) / shares
                 + quarterly_nonrecurring)
    equity = D(current["parent_equity"]) - D(current["other_equity"])
    return {"shares": shares, "equity": equity, "eps": ttm,
            "recurring_eps": tuple(value - deduction for value in ttm)}


def rail_eps(prior: dict, annual: dict, current: dict, interim: dict, final: dict) -> dict:
    if (current["prior_cmp_parent_profit"] != prior["parent_profit"]
            or current["prior_cmp_parent_recurring"] != prior["parent_recurring"]):
        raise ValueError("the filing comparative periods do not match")
    shares = D(final["after_total"])
    bought = D(final["repurchased"])
    if (shares <= 0 or D(current["shares"]) != D(final["before_total"])
            or shares + bought != D(final["before_total"])
            or shares != D(final["after_a"]) + D(final["after_h"])
            or not 0 < D(interim["repurchased_as_of_period"]) <= bought):
        raise ValueError("the buyback does not reconcile to both ordinary share classes")
    interim_principal = D(interim["repurchase_paid_pre_fee"])
    principal = D(final["repurchase_paid_pre_fee"])
    if not 0 < interim_principal <= min(principal, D(current["treasury_cost"])):
        raise ValueError("the buyback principal is inconsistent with reported treasury cost")
    profit = D(annual["parent_profit"]) + D(current["parent_profit"]) - D(prior["parent_profit"])
    recurring = (D(annual["parent_recurring"]) + D(current["parent_recurring"])
                 - D(prior["parent_recurring"]))
    equity = D(current["parent_equity"]) - (principal - interim_principal)
    return {"shares": shares, "equity": equity, "eps": (profit / shares,) * 2,
            "recurring_eps": (recurring / shares,) * 2}


def _limit(symbol: str, close: Decimal, technical: Decimal, eps: Decimal, pb_cap: Decimal) -> dict:
    cap = (eps * 15).quantize(CENT, ROUND_DOWN)
    limit = min(cap, pb_cap, technical)
    first, floors = (earliest_band_touch(symbol, close, limit, through=VALID_OPENS)
                     if limit >= CENT else (None, []))
    return {"pe_cap": cap, "limit": limit if limit >= CENT else None,
            "first_day": first, "floors": floors}


def audit(db: duckdb.DuckDBPyConnection, cutoff: datetime) -> dict:
    reference = vendor_audit(db, cutoff)
    candidates = []
    for source in reference["rows"]:
        symbol = source["symbol"]
        if symbol not in RECEIPTS:
            continue
        field_rows = _filing_inputs(db, symbol, cutoff)
        row = {"symbol": symbol, "close": source["close"],
               "technical_limit": source["technical_limit"],
               "vendor_limit": source.get("scenario_limit"), "filings": field_rows,
               "approved_shares": 0}
        if field_rows:
            fields = [item["fields"] for item in field_rows]
            value = energy_eps(*fields) if symbol == ENERGY else rail_eps(*fields)
            pb = (D("1.5") * value["equity"] / value["shares"]).quantize(CENT, ROUND_DOWN)
            if pb <= 0:
                raise ValueError("the reported ordinary equity must be positive")
            row.update(**value, pb_cap=pb)
            row["reported"] = _limit(symbol, row["close"], row["technical_limit"],
                                     value["eps"][0], pb)
            row["recurring"] = _limit(symbol, row["close"], row["technical_limit"],
                                      value["recurring_eps"][0], pb)
        candidates.append(row)
    return {"cutoff": cutoff, "rows": candidates, "cash": reference["cash"],
            "orders": [], "fills": [], "holdings": [], "execution_eligible": False}


def _table(result: dict) -> str:
    lines = [
        "| 标的 | 可信收盘 | 技术价 | 供应商情景价 | 发行人普通股口径限价 | 理论最早日 |"
        " 扣非敏感性限价 | 扣非理论最早日 | 普通股 PB 1.5 上限 | 批准股数 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in result["rows"]:
        reported, recurring = row.get("reported", {}), row.get("recurring", {})
        values = (row["symbol"], row["close"], row["technical_limit"], row["vendor_limit"],
                  reported.get("limit"), reported.get("first_day"), recurring.get("limit"),
                  recurring.get("first_day"), row.get("pb_cap"), row["approved_shares"])
        lines.append("| " + " | ".join(str(x) if x is not None else "—" for x in values) + " |")
    lines.extend(["", "| 审计截点 | 出处收据 | 买入／卖出委托 | 成交 | 持仓 | 现金 |",
                  "| --- | --- | ---: | ---: | --- | ---: |"])
    receipts = "、".join(str(f["id"]) for row in result["rows"] for f in row["filings"]) or "—"
    lines.append(f"| {result['cutoff'].isoformat()} | {receipts} | 0／0 | 0 |"
                 f" 空仓 | {result['cash']:,.2f} 元 |")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    if args.as_of.utcoffset() is None or args.as_of > datetime.now(SHANGHAI):
        parser.error("--as-of requires a timezone offset and an elapsed cutoff")
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("SET TimeZone = 'UTC'")
        db.execute("BEGIN TRANSACTION")
        result = audit(db, args.as_of)
    print(_table(result))


if __name__ == "__main__":
    main()
