"""Synthetic as-of, decision, fill and settlement contracts for the short-signal study."""

import json
from collections import deque
from datetime import date, timedelta
from decimal import Decimal as D
from statistics import median
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import (
    short_signal_attribution as attribution,
    short_signal_book as book,
    short_signal_check as check,
    short_signal_pairs as pairs,
    short_signal_panel as panel,
    short_signal_replay as replay,
)
from tests.test_mixed_cash_account import DAYS, PICKS, S, environment


@pytest.mark.parametrize("n", range(1, 18))
def test_remove_self_even_odd_ties_and_missing_readings(n):
    values = {f"s{i}": D(i//2) for i in range(n)}
    names = [*reversed(values), "missing"]
    actual = panel.peer_medians({"bank": names}, values)
    assert actual == {
        s: median(x for k, x in values.items() if k != s) for s in values if n >= 6
    }


def test_liquid_peers_exclude_self_and_shortlist_before_trend():
    rows = [
        panel.Reading(
            f"s{i:02}", "bank" if i < 10 else "other", D(30-i), D(1), D(1),
            D(0 if not i else 5 if i == 1 else 2 if i < 10 else 1), D(2 if i == 1 else 1),
        ) for i in range(24)
    ]
    evidence, queue = panel.scores(rows[::-1])
    assert [p.symbol for p in queue] == [f"s{i:02}" for i in range(1, 16)]
    assert evidence["s01"] == panel.Evidence("bank", D(5), D(2), D(1), D(1), D(2), D(1))
    assert evidence["s01"].passes("LI") is True
    assert evidence["s02"].passes("L") is False
    assert evidence["s02"].passes("I") is False
    assert panel.scores(rows) == (evidence, queue)
    short, _ = panel.scores(rows[:9])
    assert short["s01"].passes("L") is None and short["s01"].passes("LI") is None
    with pytest.raises(ValueError, match="empty"):
        panel.scores(rows[:5])
    with pytest.raises(ValueError, match="repeated"):
        panel.scores([*rows, rows[-1]])


def test_two_nonoverlapping_amount_windows_and_no_future_input():
    d = date(2025, 1, 1)
    with duckdb.connect() as con:
        con.execute("""
            CREATE SCHEMA market;
            CREATE TABLE panel AS SELECT i AS seq, DATE '2025-01-01'+i::INT AS trade_date,
                's'||j::VARCHAR AS symbol, (100+i)::DECIMAL(18,2) AS liquidity_20,
                1 AS volatility_20,1 AS momentum_60,1 AS momentum_20,-1 AS reversal_5,
                0 AS abnormal_volume_pressure FROM range(65) a(i),range(20) b(j);
            CREATE TABLE market.daily_bar AS SELECT symbol,trade_date,
                (CASE WHEN seq=64 THEN 99999 WHEN seq>58 THEN 200 ELSE 100 END)::DECIMAL(18,2)
                    AS amount, 'normal' AS special_treatment_status FROM panel;
            CREATE TABLE market.security_status_event AS SELECT symbol,trade_date,
                'normal' AS status,1 AS batch_id,'verified' AS source_name FROM panel;
        """)
        last = d+timedelta(days=63)

        def sample():
            days = panel.observations(con, last, last)
            day, rows = next(days)
            result = list(rows)
            assert len(result) == 20 and day == last
            assert result[0][8:10] == (D(158), D(1000))
            return panel.section(
                last, result, {r[1]: "bank" for r in result}, deque(),
                SimpleNamespace(admits=lambda s, day: True),
            )

        close, counts, sha = sample()
        assert counts["liquid"] == counts["peers"] == 16
        assert close.evidence["s0"].ratio == (D(200)/158).quantize(D("0.0000000001"))
        con.execute("DELETE FROM market.daily_bar WHERE trade_date>?", [last])
        assert sample() == (close, counts, sha)


def test_count_controls_intersection_and_evidence_boundaries():
    yes = panel.Evidence("a", D(3), D(2), D(1), D(1), D(2), D(1))
    readings = dict(
        a=yes._replace(m20=D(2)), b=yes._replace(adjusted=D()), c=yes,
        d=yes._replace(ratio=D(1), peers=D(1)), e=yes._replace(shock=None, peers=D(-1)),
    )
    assert not yes._replace(shock=D()).passes("L")
    assert not yes._replace(peers=D(), market=D(-2)).passes("I")
    day = panel.Close(DAYS[0], tuple(panel.Pick(s, "a", None, "short")
                                     for s in readings), readings, {})
    for key, expected in (
        ("B", "abcde"), ("L", "ac"), ("ML", "ab"), ("XL", "ac"),
        ("I", "bc"), ("MI", "ab"), ("XI", "bc"), ("LI", "c"), ("MLI", "a"), ("XLI", "c"),
    ):
        assert "".join(p.symbol for p in day.candidates(key)) == expected
    assert replay.breadth({day.day: day})["LI_matched"] == 0
    with pytest.raises(ValueError):
        day.candidates("new")


@pytest.mark.parametrize(("bought", "end"), [
    (date(2024, 1, 31), date(2024, 2, 29)), (date(2025, 1, 31), date(2025, 2, 28)),
    (date(2024, 12, 31), date(2025, 1, 31)), (date(2025, 3, 30), date(2025, 4, 30)),
    (date(2025, 1, 22), date(2025, 2, 22)),
])
def test_month_cap_uses_actual_calendar_and_two_retry_opens(bought, end):
    calendar = [bought]+[
        d for i in range(1, 47)
        if (d := bought+timedelta(days=i)).weekday() < 5 and d != end
    ]
    lot = book.Lot.from_open(calendar, 0)
    assert lot.deadline == end
    assert calendar[lot.due+2] < end < calendar[lot.due+3]
    for i in range(lot.due-1):
        lot.check(i, len(calendar), D(1), True)
        assert not lot.intent
    lot.check(lot.due-1, len(calendar), D(1), True)
    assert lot.intent == "month"


def simulate(
    name="L", fee="base", *, entries=(0,), negative=(), missing=(), rejected=(),
    invalid=(), terminate=False, offset=0, days=DAYS,
):
    batch = environment(terminate=terminate)
    for i in rejected:
        batch.inputs.quotes[S, days[i]].open = D(11 if i == 1 else 9)
    setup = book.ledger.Setup(name, 5, offset, False, fee == "stress")
    cls = book.NoImpact if fee == "F" else book.Account
    account = cls(setup, batch.funds, days, trace=True)
    for i, d in enumerate(days):
        trend = D(-1 if i in negative else 1)
        value = panel.Evidence(
            "bank", trend, D(2), D(1), D(0 if i in invalid else 1), D(".5"), D(".25"),
        )
        close = panel.Close(
            d, tuple(PICKS[:1]) if i in entries else (), {} if i in missing else {S: value},
            {} if i in missing else {S: trend},
        )
        account.step(batch.day(d), close)
    return account, account.record(fee)


@pytest.mark.parametrize(("fee", "impact"), [("F", "0"), ("base", "15"), ("stress", "50")])
def test_next_open_minimum_fees_cash_dividend_tax_and_real_end_exit(fee, impact):
    account, row = simulate(fee=fee, entries=(0, 5, 10, 15, 20))
    assert [f[1:4] for f in account.fills] == [(DAYS[1], S, 500), (DAYS[21], S, -500)]
    assert row["fees"]["commission"] == 2 and row["fees"]["impact"] == D(impact)
    assert row["fees"]["stamp_duty"] == D("2.50") and row["fees"]["transfer_fee"] == D(".10")
    assert bool(row["fees"]["handling_fee"]) == (fee == "stress")
    assert row["audit"]["held_sessions"] == row["days_held"] == row["audit"]["max_days"] == 20
    assert row["flat_days"] == 4 and row["stock_gross"] == 50 and row["tax"] == 10
    assert row["exits"] == {"end": 1}
    assert not account.holdings and row["final"] == D(50040)-row["friction"]


def test_invalidations_require_two_observations_and_survive_rejected_sales():
    args = dict(invalid=(1, 2, 3, 4), missing=(2,), rejected=(5, 6))
    basic, _ = simulate(**args)
    extra, row = simulate("XL", **args)
    assert basic.fills[-1][1] == DAYS[21]
    assert extra.fills[-1][1] == DAYS[7] and row["exits"] == {"invalid": 1}
    assert row["audit"]["rejected_sales"] == 2 and row["audit"]["missing_signal"] == 1
    assert [r[0] for r in extra.log] == [DAYS[i] for i in (0, 4, 5, 6)]
    _, trend = simulate("LI", negative=(1, 2, 3, 4), missing=(2,))
    assert trend["exits"] == {"trend": 1} and trend["days_held"] == 4
    _, action = simulate(negative=(2, 3))
    assert action["audit"]["reject_action_or_halt"] == 1 and action["days_held"] == 4


def test_rejected_entry_and_last_five_closes_can_leave_cash_uninvested():
    for kwargs in (dict(entries=()), dict(rejected=(1,)), dict(entries=(20,)), dict(offset=3)):
        account, row = simulate(**kwargs)
        assert row["flat_days"] == len(DAYS) and not account.holdings
        assert row["total"] == row["drawdown"] == 0 and row["sharpe"] is None
        assert row["audit"]["rejected_buys"] == int("rejected" in kwargs)
    _, later = simulate(entries=(0, 5), rejected=(1,))
    assert later["trace"]["fills"][0][1] == DAYS[6]


def test_unliquidated_or_unresolved_account_never_counts_as_complete():
    _, end = simulate(rejected=(21, 22, 23))
    assert "unliquidated" in end["blocked"] and end["open_positions"][S][0] == DAYS[1]
    assert end["audit"]["rejected_sales"] == 3
    _, stopped = simulate(terminate=True)
    assert "succession" in stopped["blocked"] and "total" not in stopped
    assert stopped["failed_on"] == DAYS[6] and stopped["completed_closes"] == 6


@pytest.mark.parametrize("reject", [0, 1, 2, 3])
def test_hard_deadline_and_first_overdue_date_with_real_unfilled_orders(reject):
    batch = environment()
    days = [date(2025, 1, 30)+timedelta(days=i) for i in range(70)]
    days = [d for d in days if d.weekday() < 5]
    batch.funds.days = days
    batch.funds.events = {}
    batch.inputs.events = {}
    due = days.index(date(2025, 2, 26))
    for i, d in enumerate(days):
        price = 9 if due <= i < due+reject else 10
        batch.inputs.industries[d] = {S: "bank"}
        batch.inputs.quotes[S, d] = SimpleNamespace(
            symbol=S, trade_date=d, security_type="stock", quality_status="trusted",
            is_suspect=False, is_suspended=False, adjust_type="none",
            open=D(price), high=D(11), low=D(9), close=D(10),
        )
        batch.policy.status[S, d] = "normal"
        batch.policy.bands[S, d] = ("test", D(11), D(9))
    setup = book.ledger.Setup("B", 5, 0, False, False)
    account = book.Account(setup, batch.funds, days, trace=True)
    for i, d in enumerate(days):
        proof = panel.Evidence("bank", D(1), D(1), D(), D(), D(), D())
        close = panel.Close(d, tuple(PICKS[:1]) if not i else (), {S: proof}, {S: D(1)})
        account.step(batch.day(d), close)
    row = json.loads(json.dumps(account.record("base"), default=str))
    assert row["audit"]["rejected_sales"] == reject
    assert row["trace"]["fills"][-1][1] == str(days[due+reject])
    assert row["exits"] == {"month": 1}
    if reject == 3:
        assert not pairs.valid(row) and not check.examine(row)
        assert pairs.failure(row)["first_late"] == "2025-03-03"
        assert row["overdue"][0][2] == "2025-02-28"
    else:
        assert pairs.valid(row)
        assert check.examine(row)[0]["sold"] == str(days[due+reject])


@pytest.mark.parametrize("fee", ["base", "F", "stress"])
def test_recheck_trades_dates_dividend_and_tamper_rejection(fee):
    _, raw = simulate("LI", fee=fee, rejected=(21,))
    row = json.loads(json.dumps(raw, default=str))
    rounded = check.examine(row)
    assert len(rounded) == 1 and rounded[0]["quantity"] == 500
    assert rounded[0]["cash_ex_dividends"] == -D(row["friction"])
    row["trace"]["fills"][0][5] = "10.01"
    with pytest.raises(ValueError, match="hashes"):
        check.examine(row)


@pytest.mark.parametrize("fee", ["base", "F", "stress"])
def test_rebuild_from_prices_actions_and_industry_intervals(fee):
    _, report = simulate("LI", fee=fee, rejected=(21,))
    row = pairs.annotate(json.loads(json.dumps(report, default=str)))
    trades = check.examine(row)
    dates = [str(DAYS[0]+timedelta(days=i)) for i in range(-24, len(DAYS))]
    quotes = {
        (S, d): (D(10), D(5 if i == 4 else 10), D(100 if i < 20 else 200))
        for i, d in enumerate(dates)
    }
    actions = {(S, str(DAYS[4])): [("cash_dividend", D("0.10"), D())]}
    labels = {S: [(dates[0], dates[24], "other"), (dates[24], dates[-1], "bank")]}
    market = attribution.Market(
        dates, {d: i for i, d in enumerate(dates)}, quotes, actions, labels, set(),
    )
    result = attribution.audit(market, row, trades)
    assert result[0]["net"] == row["final"]-50000
    assert result[0]["gross"] == 50 and result[0]["tax"] == 10 and result[0]["retries"] == 1
    assert len(attribution.line(("LI", False, fee, 0), result[0])) == len(attribution.HEAD)
    with pytest.raises(ValueError, match="sector"):
        attribution.audit(market._replace(labels={S: labels[S][:1]}), row, trades)
    with pytest.raises(ValueError, match="daily"):
        attribution.audit(market._replace(actions={}), row, trades)
    quotes[S, dates[0]] = (D(10), D(10), D(110))
    with pytest.raises(ValueError, match="amount"):
        attribution.audit(market, row, trades)


def test_audit_respects_signal_phase_and_count_control_membership():
    proof = ["bank", "1", ".9", None, None, "2", "3"]
    assert check.decision("MLI", proof)
    assert not check.decision("XLI", proof)
    assert not check.decision("I", proof)
    _, raw = simulate("MI", entries=(3,), offset=3)
    row = json.loads(json.dumps(raw, default=str))
    assert not check.examine(row)  # Day four is the synthetic action veto.
    with pytest.raises(ValueError, match="off-schedule"):
        check.examine(dict(row, offset=0))
