"""In-memory calendar, sector and per-share evidence for the expanded main-board panel."""

import json
from datetime import date, timedelta
from decimal import Decimal as D
from fractions import Fraction
from statistics import pstdev
from types import SimpleNamespace as Row

import pytest

from scripts.research import main_board_price_panel as p
from tests import test_main_board_opportunities as fixture

code = fixture.code


def _sample(con, days, universe, start=None):
    groups, old = fixture.run(con, days, universe)
    packed = {d: p.venue.frozen.pack(group) for d, group in groups.items()}
    tape = {d: json.loads(json.dumps(value, default=str)) for d, value in packed.items()}
    seen = {}
    report = p._panel(con, days, universe, tape, start or days[0], seen.__setitem__)
    for key in ("sessions", "sources", "source_sha256", "eligible_sha256", "rated", "removed"):
        assert report[key] == old[key]
    for d, stocks in seen.items():
        assert [c.symbol for c in stocks[:16]] == fixture.names(groups[d]["old"])
        assert [v.old_rank for v in stocks] == list(range(1, len(stocks)+1))
        selected = sorted((v for v in stocks if v.liquid), key=lambda v: (v.volatility, v.symbol))
        assert [v.symbol for v in selected[:24]] == fixture.names(groups[d]["low"])
    return {d: {v.symbol: v for v in values} for d, values in seen.items()}, report, tape


def _actual(con, *, future=0):
    # Use the same dated adjustment builder as the production replay, including its segment reset.
    con.execute("""
        CREATE TABLE sessions AS SELECT DISTINCT trade_date,seq FROM panel;
        CREATE TABLE security AS SELECT DISTINCT symbol,'stock' AS security_type,
            DATE '2010-01-01' AS list_date,NULL::DATE AS delist_date FROM panel;
        DROP TABLE panel;
        CREATE VIEW actions AS FROM market.corporate_action;
        ALTER TABLE market.daily_bar ADD COLUMN security_type VARCHAR DEFAULT 'stock';
        ALTER TABLE market.daily_bar ADD COLUMN quality_status VARCHAR DEFAULT 'trusted';
        ALTER TABLE market.daily_bar ADD COLUMN is_suspended BOOLEAN DEFAULT false;
        ALTER TABLE market.daily_bar ADD COLUMN is_suspect BOOLEAN DEFAULT false;
        ALTER TABLE market.daily_bar ADD COLUMN volume INTEGER DEFAULT 1000;
        ALTER TABLE market.daily_bar ADD COLUMN amount DECIMAL(18,4) DEFAULT 12000;
        ALTER TABLE market.daily_bar ADD COLUMN open DECIMAL(18,4) DEFAULT 10;
        UPDATE market.daily_bar b SET close=CASE
            WHEN symbol='000001.SZ' THEN 99+seq
            WHEN symbol='000002.SZ' THEN CASE WHEN seq<25 THEN 20 WHEN seq<65 THEN 10 ELSE 9 END
            WHEN symbol='000003.SZ' AND seq>=30 THEN 8
            ELSE 10 END
        FROM sessions s WHERE b.trade_date=s.trade_date;
        INSERT INTO market.corporate_action
            (symbol,ex_date,action_type,cash_dividend,transfer_share_ratio,
             rights_issue_ratio,rights_issue_price,source_name,id)
        SELECT symbol,s.trade_date,kind,cash,extra,ratio,price,'issuer',id
        FROM (VALUES
            ('000002.SZ',25,'bonus_share',0,1,0,0,1),
            ('000002.SZ',65,'cash_dividend',1,0,0,0,2),
            ('000003.SZ',30,'rights_issue',0,0,1,6,3),
            ('000004.SZ',20,'rights_issue',0,0,.3,NULL,4),
            ('000005.SZ',20,'cash_dividend',.1,0,0,0,5),
            ('000005.SZ',20,'cash_dividend',.4,0,0,0,6)
        ) t(symbol,seq,kind,cash,extra,ratio,price,id) JOIN sessions s USING(seq);
        UPDATE market.daily_bar b SET is_suspended=true FROM sessions s
            WHERE b.trade_date=s.trade_date AND (
             (b.symbol='000006.SZ' AND s.seq=20) OR (b.symbol='000008.SZ' AND s.seq=72));
        DELETE FROM market.daily_bar WHERE symbol='000007.SZ'
            AND trade_date=(SELECT trade_date FROM sessions WHERE seq=20)
    """)
    if future:
        con.execute("""
            UPDATE market.daily_bar SET close=?
            WHERE symbol='000001.SZ' AND trade_date=(SELECT trade_date FROM sessions WHERE seq=82)
        """, [future])
    p.ref.build_history(con, break_ambiguous_actions=True)


def test_complete_lagged_history_handles_distributions_rights_halts_and_gaps():
    with fixture.market(8, sessions=82) as (con, days, universe):
        _actual(con)
        seen, proof, _ = _sample(con, days, universe, days[59])
        assert list(seen) == days[59:] and proof["emitted"] == 23
        assert seen[days[59]][code(1)].lagged_60 is None  # 80 prices, not 81.
        now = seen[days[60]]
        v = now[code(1)]
        assert (v.momentum_20, v.momentum_60, v.lagged_60) == (D(".125"), D(".50"), D(".60"))
        assert v.max_gain == D(1)/160
        assert abs(v.volatility-pstdev([D(1)/n for n in range(161, 180)])) < D("1e-10")
        for s in (code(2), code(3)):
            x = now[s]
            assert x.momentum_60 == x.momentum_20 == x.lagged_60 == x.max_gain == 0
            assert x.volatility == 0 and x.z is None
        for s in map(code, range(4, 8)):
            assert now[s].momentum_60 == 0 and now[s].lagged_60 is None
            assert seen[days[79]][s].lagged_60 is None
            assert seen[days[80]][s].lagged_60 == 0
        assert code(8) not in now
        recent = seen[days[71]][code(8)]
        assert recent.max_gain is recent.momentum_20 is None
        assert recent.momentum_60 is recent.lagged_60 is None


def test_later_quote_cannot_change_any_earlier_panel_value():
    def before_and_after(future):
        with fixture.market(8, sessions=63) as (con, days, universe):
            _actual(con, future=future)
            seen, _, _ = _sample(con, days, universe, days[60])
            return seen[days[60]], seen[days[61]][code(1)]

    early, late = before_and_after(0)
    same, changed = before_and_after(1000)
    assert early == same and late != changed
    assert late.lagged_60 == changed.lagged_60


def _simple(con):
    con.execute("ALTER TABLE panel ADD COLUMN momentum_20 DECIMAL(24,10) DEFAULT -.10")


def test_rank_coverage_uses_only_status_eligible_names_even_outside_old_shortlists():
    with fixture.market(37) as (con, days, universe):
        _simple(con)
        con.execute("""
            UPDATE panel SET liquidity_20=1, volatility_20=.1;
            UPDATE panel SET volatility_20=.01 WHERE symbol='000037.SZ';
            UPDATE control.market.security_status_event SET status='st' WHERE symbol='000001.SZ';
            DELETE FROM control.market.security_status_event WHERE symbol='000002.SZ';
            UPDATE market.daily_bar SET special_treatment_status='ST' WHERE symbol='000003.SZ';
            UPDATE panel SET momentum_60=NULL WHERE symbol='000036.SZ'
        """)
        universe.master.pop(code(4))
        seen, report, _ = _sample(con, days, universe)
        assert report["coverage"]["eligible"] == 33*3
        first = seen[days[0]]
        assert list(first) == [code(37), *(code(i) for i in range(5, 37))]
        assert first[code(37)].old_rank == 1 and not first[code(37)].liquid
        assert first[code(31)].liquidity_rank == 27 and first[code(31)].liquid
        assert not first[code(32)].liquid
        assert first[code(36)].momentum_20 == D("-.1") and first[code(36)].z is None


def test_cash_uses_completed_years_and_current_unadjusted_price_without_lookahead():
    with fixture.market(8) as (con, days, universe):
        _simple(con)
        fixture.dividends(con, 6)
        con.execute("""
            UPDATE market.daily_bar SET close=3 WHERE symbol='000001.SZ';
            UPDATE control.market.security_industry_history SET effective_to='2024-01-04'
                WHERE symbol='000001.SZ';
            INSERT INTO control.market.security_industry_history VALUES
                ('000001.SZ','2024-01-05',NULL,'next','later');
            INSERT INTO market.corporate_action (symbol,ex_date,action_type,
                cash_dividend,source_name,id) VALUES
                ('000001.SZ','2024-01-03','cash_dividend',5,'issuer',88),
                ('000001.SZ','2024-01-05','mixed',.2,'issuer',89);
            DELETE FROM market.corporate_action WHERE symbol='000002.SZ' AND year(ex_date)=2022
        """)
        seen, _, _ = _sample(con, days, universe)
        first, second, last = [seen[d][code(1)] for d in days]
        assert [v.industry for v in (first, second, last)] == ["one", "unknown", "next"]
        assert first.cash_3y == second.cash_3y == D(".3")
        assert first.yield_score == second.yield_score == Fraction(1, 30)
        assert last.cash_3y is last.yield_score is None
        assert seen[days[0]][code(2)].yield_score is None


@pytest.mark.parametrize("change", ["industry", "z", "rank"])
def test_any_changed_prior_identity_or_ordinal_blocks_even_before_first_emit(change):
    with fixture.market(24) as (con, days, universe):
        _simple(con)
        _, _, tape = _sample(con, days, universe)
        rows, arms = tape[days[0]]
        if change == "rank":
            arms["old"].reverse()
        else:
            rows[0][{"industry": 1, "z": 3}[change]] = "1"
        with pytest.raises(ValueError, match="original"):
            p._panel(con, days, universe, tape, days[-1], lambda *a: pytest.fail("leaked day"))


def _timeline(start, end, n):
    return [start+timedelta(days=i*(end-start).days//(n-1)) for i in range(n)]


def test_stream_pin_common_horizon_and_order_even_after_earlier_warmup(monkeypatch):
    periods, calls, progress, emitted = {}, [], [], []
    first = date(2021, 1, 18)
    for label in p.ranks.study.PERIODS:
        part = p.ref.PERIODS[label]
        if label == "early":
            periods[label] = (
                _timeline(part.start, first-timedelta(days=1), 170)
                + _timeline(first, part.end, part.sessions-170)
            )
        else:
            periods[label] = _timeline(part.start, part.end, part.sessions)
    days = sum(periods.values(), [])
    h = Row(
        days=days, reports={"synthetic": True},
        proof={"archive_sha256": p.venue.SHA256, "common_calendar": p.digest(days[-1440:])},
        verify=lambda: calls.append("end"), verify_derived=lambda: calls.append("start"),
    )
    monkeypatch.setattr(p, "REPORTS_SHA", p.digest(h.reports))
    monkeypatch.setattr(p, "INPUT_SHA", p.digest(h.proof))

    def segment(history, label, start, observe):
        calls.append(label)
        assert start == first and history is h
        for d in periods[label]:
            if d >= first:
                observe(d, ())
        return {"coverage": {"eligible": 1}}

    monkeypatch.setattr(p, "_segment", segment)
    result = p.stream(h, lambda d, rows: emitted.append(d), progress=lambda *a: progress.append(a))
    assert calls == ["start", "early", "original", "bridge", "recent", "end"]
    assert emitted == days[-1440:]
    assert result["coverage"]["eligible"] == 4
    assert result["sessions"] == 1440
    assert progress[-1] == ("recent", 1440, days[-1])
    assert ("early", 430, p.ref.PERIODS["early"].end) in progress

    periods["bridge"].pop(1)
    with pytest.raises(ValueError, match="repeated"):
        p.stream(h, lambda *_: None)
    h.reports["changed"] = True
    with pytest.raises(ValueError, match="original"):
        p.stream(h, lambda *_: None)


def test_null_return_inside_an_otherwise_dense_81_price_window_is_not_skipped():
    with fixture.market(3, sessions=62) as (con, days, universe):
        _simple(con)
        con.execute("UPDATE panel SET ret_1d=NULL WHERE symbol='000001.SZ' AND seq=2")
        seen, _, _ = _sample(con, days, universe, days[60])
        assert seen[days[60]][code(1)].lagged_60 is None
        assert seen[days[60]][code(2)].lagged_60 == D(".15")
        assert seen[days[61]][code(1)].lagged_60 == D(".15")
