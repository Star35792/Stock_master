"""Isolated auction-volume sensitivity; not an estimate of queue priority."""

from dataclasses import dataclass, replace
from decimal import Decimal

from scripts.research import mixed_cash_orders as orders


@dataclass(frozen=True)
class Partial:
    filled: int
    remaining: int
    cash_change: Decimal
    friction: Decimal
    reason: str


def constrained(market, order, held, stress, blocked, lots):
    """Cap one eligible instruction. Never credit a rejected or unfilled quantity.

    A hypothetical integer lot cap is supplied externally. No daily OHLC volume or
    subsequent book is used to infer liquidity at the auction. Odd-lot-only exits
    execute only if the whole remainder fits.
    """
    if type(lots) is not int or lots < 0:
        raise ValueError("nonnegative lot capacity required")
    original = order.quantity
    args = held, stress, blocked
    q, status = orders.execute(market, order, *args, tariffs=orders.HUAXIN)
    if q is None or lots == 0:
        return Partial(0, original, Decimal(), Decimal(), status if q is None else "no_capacity")
    n = min(abs(original), lots * orders.LOT)
    size = n if original > 0 else -n
    if size != original:
        q, status = orders.execute(
            market, replace(order, quantity=size), *args, tariffs=orders.HUAXIN
        )
        if q is None:
            return Partial(0, original, Decimal(), Decimal(), status)
        status = "partial"
    return Partial(size, original - size, q.cash_change, q.total_cost, status)


def verify_traces(trial, c):
    """Audit available trace fills after replay. Never feed daily data to the auction."""
    from collections import Counter
    from datetime import date

    rows = trial["result"]
    ledgers = 0
    fills = []
    bands = Counter()
    split_count = 0
    # Only the original archived trace sample has complete fill details.
    for window in [rows["continuous"], *rows["windows"]]:
        for book in window["accounts"]:
            if "trace" not in book:
                continue
            ledgers += 1
            amounts = Counter()
            for line in book["trace"]["fills"]:
                signal, day, symbol, n, limit, price, fee, change, cash, source, _ = line
                px = Decimal(price)
                when = date.fromisoformat(day)
                side = "buy" if n > 0 else "sell"
                cost = orders.quote(
                    book["stress"], symbol, when, side, px, abs(n), tariffs=orders.HUAXIN
                )
                if (
                    cost.cash_change != Decimal(change)
                    or cost.total_cost != Decimal(fee)
                    or Decimal(cash) < 0
                    or not n
                    or n > 0
                    and n % orders.LOT
                    or (px > Decimal(limit) if n > 0 else px < Decimal(limit))
                ):
                    raise ValueError(f"cash, lot or limit disagreement {day} {symbol}")
                for component in book["fees"]:
                    amounts[component] += getattr(cost, component)
                if abs(n) > orders.LOT:
                    # A bounded per-order diagnostic, not a return or liquidity projection.
                    partial = orders.quote(
                        book["stress"], symbol, when, side, px, orders.LOT, tariffs=orders.HUAXIN
                    )
                    if (
                        partial.commission < Decimal(1)
                        or (n > 0 and partial.cash_change <= cost.cash_change)
                        or (n < 0 and partial.cash_change >= cost.cash_change)
                    ):
                        raise ValueError("one-lot bound violated")
                    split_count += 1
                bands[source] += 1
                fills.append((signal, day, symbol, n, price))
            if (
                len(book["trace"]["fills"]) != book["trades"]
                or any(amounts[k] != Decimal(v) for k, v in book["fees"].items())
                or sum(amounts.values()) != Decimal(book["friction"])
            ):
                raise ValueError("trace fee breakdown does not reconcile")
    if not fills:
        raise ValueError("no representative fills")
    c.execute(
        "CREATE TEMP TABLE traced(signal DATE, trade_date DATE, symbol VARCHAR, "
        "n INTEGER, px DECIMAL(18,4))"
    )
    c.executemany("INSERT INTO traced VALUES (?,?,?,?,?)", fills)
    counts = c.execute("""
        WITH sessions AS (
            SELECT trade_date,lag(trade_date) OVER (ORDER BY trade_date) AS prior
            FROM lake.market.trading_calendar WHERE is_open AND exchange='SH'
        ), status AS (
            SELECT symbol,trade_date,min(status) AS state,count(distinct status) AS variants
            FROM lake.market.security_status_event
            SEMI JOIN traced USING (symbol,trade_date) GROUP BY symbol,trade_date
        )
        SELECT count(*),count(distinct (f.symbol,f.trade_date)),
            countif(f.signal IS DISTINCT FROM s.prior),
            countif(b.open IS DISTINCT FROM f.px OR b.is_suspended IS DISTINCT FROM false
                    OR b.is_suspect IS DISTINCT FROM false
                    OR b.quality_status IS DISTINCT FROM 'trusted'
                    OR b.security_type IS DISTINCT FROM 'stock'),
            countif(sec.list_date IS NULL OR f.trade_date<sec.list_date
                    OR sec.delist_date IS NOT NULL AND f.trade_date>=sec.delist_date),
            countif(t.variants IS DISTINCT FROM 1 OR t.state NOT IN ('normal','st','star_st')
                    OR f.n>0 AND t.state!='normal'),
            countif(b.volume IS NULL OR b.volume<=0 OR b.amount IS NULL OR b.amount<=0)
        FROM traced f LEFT JOIN sessions s USING(trade_date)
        LEFT JOIN status t USING(symbol,trade_date)
        LEFT JOIN lake.market.daily_bar b USING(symbol,trade_date)
        LEFT JOIN lake.market.security sec USING(symbol)
    """).fetchone()
    if counts[0] != len(fills) or any(counts[2:6]):
        raise ValueError(f"auction trace conflicts: {counts}")
    return dict(
        ledgers=ledgers,
        fills=len(fills),
        keys=counts[1],
        multi_lot=split_count,
        missing_or_nonpositive_daily_activity=counts[6],
        band_sources=dict(bands),
        research_only=True,
        tradability_verified=False,
    )


def frozen_trace():
    import duckdb

    from scripts.research import lake_paired_report as report, migrate_research_lake as lake

    trial = report.read_archive(report.FROZEN, "trial", report.TRIAL_HASH)
    ready = lake.verify_ready()
    if ready["snapshot"] != trial["snapshot"]:
        raise ValueError("snapshot differs from the traces")
    with duckdb.connect(config={"threads": 2, "memory_limit": "2GB"}) as c:
        lake.attach(c, lake.ROOT, snapshot=ready["snapshot"])
        return verify_traces(trial, c)


if __name__ == "__main__":
    print(frozen_trace())
