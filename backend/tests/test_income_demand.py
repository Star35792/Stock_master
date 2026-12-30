"""No archives or live connections. The snapshot views here are synthetic in-memory tables."""

from datetime import date, timedelta
from decimal import Decimal as D, localcontext
from itertools import combinations
from random import Random
from types import SimpleNamespace as Row

import pytest

from app.strategies.income_demand import WINDOW, DailyTrade, demand_score, entry_symbols
from scripts.research import income_demand as rule
from tests.test_pure_stock_positions import CAPITAL, DAY, SYMBOLS, _case, _menu

DAYS = [date(2025, 1, 1) + timedelta(days=i) for i in range(WINDOW + 1)]


def test_exact_tied_amount_ranks_match_pairwise_sign_differences():
    random = Random(20261230)
    with localcontext(prec=2):
        for _ in range(12):
            trades = {}
            for d in DAYS:
                shares = random.randrange(1, 8) * 10**13
                trades[d] = DailyTrade(1000, shares, shares * 1000 + random.choice((-1, 0, 1)))
            sample = list(trades.values())[:-1]
            expected = sum(
                (a.direction - b.direction)
                * ((a.amount_fen > b.amount_fen) - (a.amount_fen < b.amount_fen))
                for a, b in combinations(sample, 2)
            )
            assert demand_score(DAYS[:-1], trades) == expected
            assert demand_score(DAYS[:-1], {d: trades[d] for d in DAYS[:-1]}) == expected
    assert demand_score(DAYS[:-1], dict.fromkeys(DAYS, DailyTrade(1001, 100, 100000))) == 0
    assert demand_score(DAYS[:-1], {d: trades[d] for d in DAYS[1:]}) is None
    with pytest.raises(ValueError, match="calendar"):
        demand_score([DAYS[1], *DAYS[1:-1]], trades)
    with pytest.raises(ValueError, match="whole"):
        DailyTrade(1000, True, 1000)


def test_count_control_uses_observable_names_before_cash_and_existing_holdings():
    menu = _menu(4)
    menu.demand = rule.Signal(
        DAY, SYMBOLS[:4], (None, -1, 1, 0), ("missing", None, None, None), "x"
    )
    held = {SYMBOLS[1]: 100}
    book, market = _case(rule.NAME, holdings=held)
    book.prices, book.cash = dict.fromkeys(held, D(10)), CAPITAL - 1000
    plan = rule.policy(rule.NAME).decide(book, market, menu, CAPITAL)
    assert list(plan) == [SYMBOLS[1], SYMBOLS[2]]
    assert plan[SYMBOLS[2]].shares == 500
    assert rule.policy(rule.MATCHED).decide(book, market, menu, CAPITAL) is None
    market.reservation = lambda s: (None, None) if s == SYMBOLS[2] else (D(11), D(9))
    assert rule.policy(rule.NAME).decide(book, market, menu, CAPITAL) is None
    assert len(menu.close["income"]) == 4
    menu.demand = menu.demand._replace(day=DAY + timedelta(days=1))
    with pytest.raises(ValueError, match="disagree"):
        rule.policy(rule.NAME).decide(book, market, menu, CAPITAL)
    with pytest.raises(ValueError, match="shortlist"):
        entry_symbols(("a", "a"), (1, -1))
    with pytest.raises(ValueError, match="shortlist"):
        entry_symbols(("a",), (1801,))


def _menus():
    return {d: Row(day=d, close=_menu(4).close) for d in DAYS[-2:]}


@pytest.fixture
def snapshot(monkeypatch):
    edits = []

    def install(con, release):
        assert release == rule.lake_market.src.TAG
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE SCHEMA market;
            CREATE TABLE control.market.trading_calendar AS
                SELECT exchange,DATE '2025-01-01'+i::INT trade_date,true is_open
                FROM (VALUES ('SH'),('SZ')) e(exchange) CROSS JOIN range(61) d(i);
            CREATE TABLE control.market.security AS
                SELECT '60000'||i||'.SH' symbol, '60000'||i raw_symbol, 'SH' exchange,
                       'stock' security_type, 'CNY' currency,
                       DATE '2020-03-06' list_date, NULL::DATE delist_date
                FROM range(1,5) d(i);
            CREATE TABLE market.daily_bar AS
                SELECT symbol,DATE '2025-01-01'+i::INT trade_date, 'none' adjust_type,
                       security_type, 'trusted' quality_status, false is_suspect,
                       false is_suspended, 'fixture' source_name,
                       row_number() OVER (ORDER BY symbol,i) selected_raw_id,
                       10.00 AS open, 11.00 high, 9.00 low,
                       CASE WHEN symbol='600003.SH' THEN 10.00
                            WHEN (i<30)=(symbol='600001.SH') THEN 10.10 ELSE 9.90 END AS close,
                       (i+1)*1000.00 volume, (i+1)*10000.00 amount
                FROM control.market.security CROSS JOIN range(61) d(i);
            CREATE TABLE control.market.security_status_event AS
                SELECT symbol,trade_date,'normal' status,source_name,42 batch_id
                FROM market.daily_bar;
            DELETE FROM market.daily_bar WHERE symbol='600004.SH' AND trade_date='2025-01-15';
        """)
        monkeypatch.setattr(rule, "CATALOG", rule.scope.catalog(con).sha256)
        for sql in edits:
            con.execute(sql)
        return True

    monkeypatch.setattr(rule.lake_market, "install", install)
    token = rule.lake_market._active.set(rule.SNAPSHOT)
    try:
        yield edits
    finally:
        rule.lake_market._active.reset(token)


def test_snapshot_extraction_keeps_gaps_ties_queue_identity_and_causality(snapshot):
    history, menus = Row(days=DAYS), _menus()
    daily, proof = rule.prepare(history, menus)
    first = daily[DAYS[-2]]
    assert first.scores == (-1800, 1800, 0, None)
    assert (proof["candidates"], proof["observed"], proof["changed_days"]) == (8, 6, 2)
    assert proof["reasons"] == {"missing_bar": 2}
    assert proof["positive"] == proof["zero"] == proof["negative"] == 2
    rule.verify(daily, proof, menus)
    with pytest.raises(TypeError):
        daily[first.day] = None
    for change in (dict(input_sha256="modified"), dict(scores=(-1, 1, 0, None))):
        changed = {**daily, first.day: first._replace(**change)}
        with pytest.raises(ValueError, match="receipt"):
            rule.verify(changed, proof, menus)
    snapshot.append("UPDATE market.daily_bar SET close=9.80 WHERE trade_date='2025-03-02'")
    other, revised = rule.prepare(history, menus)
    assert other[first.day] == first and proof["input_sha256"] != revised["input_sha256"]
    assert daily[DAYS[-1]].scores != other[DAYS[-1]].scores
    menus[DAYS[-1]].demand = other[DAYS[-1]]
    with pytest.raises(ValueError, match="misaligned"):
        rule.verify(daily, proof, menus)


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        ("UPDATE market.daily_bar SET amount=1", "infeasible_trades"),
        ("UPDATE market.daily_bar SET volume=volume+.01", "infeasible_trades"),
        ("UPDATE market.daily_bar SET is_suspect=true", "untrusted_bar"),
        ("UPDATE control.market.security_status_event SET status='suspended'", "blocked_status"),
        ("UPDATE control.market.security_status_event SET batch_id=NULL", "missing_status"),
        (
            "INSERT INTO control.market.security_status_event "
            "SELECT symbol, trade_date,'st','other',43 FROM market.daily_bar",
            "blocked_status",
        ),
    ],
)
def test_unusable_history_stays_out_of_both_arms(snapshot, edit, reason):
    snapshot.append(edit)
    daily, proof = rule.prepare(Row(days=DAYS), _menus())
    assert proof["observed"] == 0 and proof["reasons"][reason] >= 6
    assert all(item.scores == (None,) * 4 for item in daily.values())


def test_duplicate_source_or_incomplete_calendar_blocks_preparation(snapshot):
    with pytest.raises(ValueError, match="prehistory"):
        rule.prepare(Row(days=DAYS[1:]), _menus())
    snapshot.append("UPDATE market.daily_bar SET selected_raw_id=1")
    with pytest.raises(ValueError, match="source identity"):
        rule.prepare(Row(days=DAYS), _menus())


def test_no_implicit_market_reader():
    with pytest.raises(ValueError, match="snapshot"):
        rule.prepare(Row(days=DAYS), _menus())
