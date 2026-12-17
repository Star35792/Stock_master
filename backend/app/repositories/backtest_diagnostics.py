"""Read snapshots from the existing research store and daily market view."""

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import duckdb

from app.config.settings import settings
from app.repositories.market.price_limit_evidence import TRUSTED_STOCK_BAR
from app.repositories.portfolio_monitoring import INDUSTRY_JOIN


@dataclass(frozen=True)
class Fill:
    day: date
    symbol: str
    side: str
    quantity: int
    reference: Decimal
    price: Decimal
    fees: Decimal
    cash_after: Decimal

    @property
    def signed_quantity(self) -> int:
        return self.quantity if self.side == "buy" else -self.quantity


@dataclass(frozen=True)
class Ledger:
    run_id: int
    initial: Decimal
    final: Decimal
    total_return: Decimal
    start: date
    end: date
    params: dict
    data_version: str
    code_version: str
    fills: list[Fill]
    equity: list[tuple]
    positions: list[tuple]


def read_ledger(run_id: int) -> Ledger:
    with duckdb.connect(settings.research_db_path, read_only=True) as db:
        header = db.execute(
            """SELECT initial_cash,final_equity,total_return,start_date,end_date,
                      parameters,data_version,code_version
               FROM strategy.backtest_run WHERE id=? AND status='success'""",
            [run_id],
        ).fetchone()
        if not header:
            raise ValueError("Expected a successful backtest")
        fills = db.execute(
            """SELECT trade_date,symbol,side,quantity,reference_price,fill_price,
                      commission,cash_after
               FROM strategy.backtest_trade WHERE run_id=? ORDER BY trade_date,id""",
            [run_id],
        ).fetchall()
        equity = db.execute(
            """SELECT trade_date,cash,market_value,total_equity FROM strategy.backtest_equity
               WHERE run_id=? ORDER BY trade_date""",
            [run_id],
        ).fetchall()
        positions = db.execute(
            """SELECT trade_date,symbol,quantity,close,market_value FROM strategy.backtest_position
               WHERE run_id=? ORDER BY trade_date,symbol""",
            [run_id],
        ).fetchall()
    return Ledger(
        run_id,
        *header[:5],
        json.loads(header[5]),
        *header[6:],
        [Fill(*row) for row in fills],
        equity,
        positions,
    )


def peers(db, ledger: Ledger):
    """Return starting labels and prices. Calendar alignment is checked in the service."""
    return db.execute(
        f"""SELECT b.trade_date,b.symbol,h.industry,b.close
            FROM market.daily_bar b {INDUSTRY_JOIN}
            WHERE {TRUSTED_STOCK_BAR} AND b.is_suspended IS FALSE AND b.close>0
              AND b.trade_date BETWEEN ? AND ? ORDER BY b.trade_date,b.symbol""",
        [ledger.start, ledger.end],
    ).fetchall()


def exposures(db, ledger: Ledger, symbols: list[str]):
    result = {}
    for spec in ledger.params.get("factor_specs", []):
        name, version = spec["factor_name"], spec["factor_version"]
        rows = db.execute(
            """SELECT trade_date,symbol,value,run_id FROM factor.factor_value
               WHERE factor_name=? AND factor_version=? AND trade_date BETWEEN ? AND ?
                 AND symbol IN (SELECT unnest(?)) AND value IS NOT NULL
               ORDER BY trade_date,symbol""",
            [name, version, ledger.start, ledger.end, symbols],
        ).fetchall()
        values = {(day, s): (v, run) for day, s, v, run in rows}
        if len(values) != len(rows):
            raise ValueError("Duplicate factor exposure")
        result[f"{name}@{version}"] = values
    return result
