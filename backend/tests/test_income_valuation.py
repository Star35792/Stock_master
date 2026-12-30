"""Independent valuation arithmetic, whole-pool ranks and the frozen quote adapter."""

import json
from datetime import date
from decimal import Decimal as D, localcontext
from fractions import Fraction
from statistics import median
from types import SimpleNamespace

import pytest

from app.strategies import income_valuation as model
from scripts.research import income_valuation as rule
from tests.test_main_board_price_queues import _stock

DAY = date(2021, 1, 18)


def test_exact_ratios_use_paired_years_and_constant_payout_reduces_to_price():
    with localcontext(prec=2):
        # Annual yields .05, .10 and .02. The median is from the first year.
        rates = model.basis((D(".15"), D(".60"), D(".20")), (300, 600, 1000))
        assert rates.at(D(4)) == (1, Fraction(19, 240), Fraction(3, 2), Fraction(1, 20))
        flat = model.basis((D(".01417"),) * 3, (1333, 1111, 1555))
        q, n, p, y = flat.at(D("10.01"))
        assert q == p == Fraction(1333, 1001) and n == y
        assert q > flat.at(D("10.010000000000000001"))[0]
    with pytest.raises(ValueError):
        model.basis((D(1), D(1), D()), (100, 100, 100))
    with pytest.raises(ValueError):
        model.basis((D(1),) * 3, (100, 100, True))
    with pytest.raises(ValueError):
        flat.at(1.0)


def _pool(size):
    rows, inputs = [], {}
    for i in range(1, size + 1):
        annual = None if i % 7 == 0 else (D(i % 4 + 1), D(2), D(i % 3 + 1))
        close = D(i % 8 + 6)
        total = sum(annual) if annual else None
        stock = _stock(i, now="0" if i % 5 == 0 else ".1")._replace(
            volatility=D(i % 6 + 1),
            liquidity=D(12 - i % 4),
            cash_3y=total,
            yield_score=Fraction(total) / (3 * int(close)) if annual else None,
        )
        rows.append(stock)
        inputs[stock.symbol] = rule.stocks.panel.SelectionInputs(close, annual, None)
    return rows, inputs


def test_rank_matches_pairwise_oracle_with_equalities_incomplete_anchors_and_rejections():
    rows, inputs = _pool(35)
    ends = {
        y: rule.YearEnd(
            date(y, 12, 28),
            {
                r.symbol: 100 * ((i * y) % 13 + 1)
                for i, r in enumerate(rows, 1)
                if y != 2019 or i % 9
            },
            {},
            "x",
        )
        for y in range(2018, 2021)
    }
    result = rule.decide(DAY, rows, inputs, ends)
    assert result.complete == 27 and dict(result.excluded) == {
        "outside_listing": 3,
        "no_cash_history": 5,
    }
    assert result.original == tuple(p.symbol for p in rule.stocks.day(rows)[0]["income"])

    def twice(xs, x):
        return sum(2 * (t < x) + (t == x) for t in xs) - 1

    values = {}
    for s, (close, cash, _) in inputs.items():
        if cash and s in ends[2019].prices:
            prices = [Fraction(e.prices[s], 100) for e in ends.values()]
            yields = [Fraction(d) / p for d, p in zip(cash, prices, strict=True)]
            latest = Fraction(cash[-1]) / Fraction(close)
            values[s] = (
                latest / sorted(yields)[1],
                Fraction(sum(cash)) / (3 * Fraction(close)),
                median(prices) / Fraction(close),
                latest,
            )
    common = {
        r.symbol: twice([t.volatility for t in rows], r.volatility)
        + twice([-t.liquidity for t in rows], -r.liquidity)
        for r in rows
    }
    for k, name in enumerate(rule.ARMS):
        column = {s: -v[k] for s, v in values.items()}
        scores = {
            s: v + (twice(column.values(), column[s]) if s in column else 68)
            for s, v in common.items()
        }
        head = sorted(rows, key=lambda r: (scores[r.symbol], r.symbol))[:16]
        expected = tuple(r.symbol for r in head if r.momentum_60 > 0)
        assert tuple(p.symbol for p in result.queues[name]) == expected
        assert result.missing[name] == tuple(s for s in expected if s not in values)
    assert len(set(result.queues.values())) == 4
    with pytest.raises(ValueError, match="cash years"):
        rule.decide(DAY, [rows[0]._replace(cash_3y=D(7)), *rows[1:]], inputs, ends)
    with pytest.raises(ValueError, match="cash years"):
        rule.decide(DAY, [*rows[:8], rows[8]._replace(cash_3y=D(7)), *rows[9:]], inputs, ends)


def test_missing_is_last_not_excluded_and_trend_is_checked_only_after_the_cut():
    names = [f"{i:06}.SZ" for i in range(1, 19)]
    common = {s: 60 for s in reversed(names)}
    common[names[0]] = 0
    ranks = {s: 16 for s in names[1:]}
    positive = set(names) - {names[1]}
    assert model.shortlist(common, ranks, positive) == (names[0], *names[2:16])


def test_all_arms_resolve_a_near_tie_before_applying_symbol_order():
    rows = []
    inputs = {}
    for i, close in enumerate((D("10.000000000000000002"), D("10.000000000000000001")), 1):
        stock = _stock(i, payout=Fraction(1) / Fraction(close))._replace(cash_3y=D(3))
        rows.append(stock)
        inputs[stock.symbol] = rule.stocks.panel.SelectionInputs(close, (D(1),) * 3, None)
    ends = {
        y: rule.YearEnd(date(y, 12, 31), dict.fromkeys(inputs, 1000), {}, "x")
        for y in range(2018, 2021)
    }
    with localcontext(prec=2):
        day = rule.decide(DAY, rows, inputs, ends)
    assert day.original == (rows[1].symbol, rows[0].symbol)
    assert all(tuple(p.symbol for p in seq) == day.original for seq in day.queues.values())
    with pytest.raises(ValueError, match="year"):
        rule.decide(DAY, rows, inputs, {**ends, 2020: ends[2019]})


@pytest.fixture
def snapshot(monkeypatch):
    # Sparse synthetic exchange calendar, with two December sessions in each past year.
    days = sorted(
        [DAY, date(2026, 12, 25), *(date(y, 12, i) for y in rule.YEARS for i in (27, 28))]
    )
    sample = [d for d in days if d >= DAY]
    edits = []

    def install(con, release):
        assert release == rule.lake_market.src.TAG
        con.execute("CREATE TABLE dates AS SELECT unnest(?) trade_date", [days])
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE SCHEMA market;
            CREATE TABLE control.market.trading_calendar AS
                SELECT exchange,trade_date,true is_open
                FROM (VALUES ('SH'),('SZ')) e(exchange) CROSS JOIN dates;
            CREATE TABLE control.market.security AS
                SELECT '00000'||i||'.SZ' symbol,'00000'||i raw_symbol,'SZ' exchange,
                       'stock' security_type,'CNY' currency,
                       DATE '2010-01-01' list_date,NULL::DATE delist_date FROM range(1,9) r(i);
            CREATE TABLE market.daily_bar AS
                SELECT symbol,trade_date,'none' adjust_type,security_type,
                       'trusted' quality_status,false is_suspect,false is_suspended,
                       'fixture' source_name,
                       row_number() OVER (ORDER BY symbol,trade_date) selected_raw_id,
                       10.00 AS open,11.00 high,9.00 low,10.00 AS close,
                       1000.00 volume,10000.00 amount FROM control.market.security CROSS JOIN dates;
            CREATE TABLE control.market.security_status_event AS
                SELECT symbol,trade_date,'normal' status,source_name,42 batch_id
                FROM market.daily_bar;
            DELETE FROM market.daily_bar WHERE symbol='000001.SZ' AND trade_date='2020-12-28';
            UPDATE market.daily_bar SET amount=1 WHERE symbol='000002.SZ';
            UPDATE market.daily_bar SET is_suspended=true WHERE symbol='000003.SZ';
            INSERT INTO control.market.security_status_event
                SELECT symbol,trade_date,'st','other',43
                FROM market.daily_bar WHERE symbol='000004.SZ';
        """)
        monkeypatch.setattr(rule.quotes, "CATALOG", rule.quotes.scope.catalog(con).sha256)
        for sql in edits:
            con.execute(sql)
        return True

    def stream(history, observe, *, selection_inputs, progress):
        assert history.days == days and selection_inputs
        rows, inputs = _pool(8)
        for d in sample:
            observe(d, rows, inputs, {})
        return {"test": True}

    monkeypatch.setattr(rule.stocks.panel, "stream", stream)
    monkeypatch.setattr(rule.stocks.panel.venue, "SAMPLE", len(sample))
    monkeypatch.setattr(rule.reference, "SOURCE", rule.digest({"test": True}))
    monkeypatch.setattr(rule.lake_market, "install", install)
    token = rule.lake_market._active.set(rule.SNAPSHOT)
    try:
        yield SimpleNamespace(days=days), edits
    finally:
        rule.lake_market._active.reset(token)


def test_exact_year_end_quotes_and_no_information_from_later_years(snapshot):
    history, edits = snapshot
    daily, proof = rule.prepare(history)
    first = daily[DAY]
    assert dict(first.excluded) == dict(
        missing_bar=1, infeasible_trades=1, untrusted_bar=1, blocked_status=1, no_cash_history=1
    )
    assert first.complete == 3
    assert proof["excluded"]["missing_bar"] == 7  # 2021 through 2023, no fallback to Dec 27
    for arm in rule.ARMS:
        assert set(first.missing[arm]) == {f"{i:06}.SZ" for i in (1, 2, 3, 4, 7)}
    edits.append("UPDATE market.daily_bar SET close=9.90 WHERE trade_date='2021-12-28'")
    later, new = rule.prepare(history)
    assert later[DAY] == first
    assert later[date(2021, 12, 28)] == daily[date(2021, 12, 28)]
    assert later[date(2022, 12, 27)] != daily[date(2022, 12, 27)]
    assert new["inputs_sha256"] != proof["inputs_sha256"]
    edits.append("UPDATE market.daily_bar SET selected_raw_id=1")
    with pytest.raises(ValueError, match="source identity"):
        rule.prepare(history)


def test_proof_is_json_stable_and_rejects_reordered_or_changed_signals(snapshot):
    history, _ = snapshot
    daily, proof = rule.prepare(history)
    rule.verify(daily, json.loads(json.dumps(proof, sort_keys=True)))
    first = daily[DAY]
    with pytest.raises(TypeError):
        first.queues[rule.NAME] = ()
    with pytest.raises(TypeError):
        daily[DAY] = None
    with pytest.raises(ValueError):
        rule.validate_proof(dict(proof, snapshot=132))
    with pytest.raises(ValueError):
        rule.verify(dict(reversed(daily.items())), proof)
    changed = dict(first.queues)
    changed[rule.NAME] = tuple(reversed(changed[rule.NAME]))
    with pytest.raises(ValueError):
        rule.verify({**daily, DAY: first._replace(queues=changed)}, proof)
    del proof["proof_sha256"]
    proof["counts"][rule.NAME]["missing"] = proof["eligible"]
    with pytest.raises(ValueError, match="coverage"):
        rule.validate_proof(dict(proof, proof_sha256=rule.digest(proof)))


def test_holidays_and_coverage_require_both_exchange_calendars(snapshot):
    history, edits = snapshot
    edits.append(
        "DELETE FROM control.market.trading_calendar "
        "WHERE exchange='SZ' AND trade_date='2021-12-28'"
    )
    with pytest.raises(ValueError, match="calendar"):
        rule.prepare(history)


def test_no_implicit_source():
    with pytest.raises(ValueError, match="snapshot"):
        rule.prepare(None)
