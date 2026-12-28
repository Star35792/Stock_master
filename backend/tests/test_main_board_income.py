from collections import Counter
from datetime import date, timedelta
from decimal import Decimal as D
from fractions import Fraction
from types import SimpleNamespace as Row

import duckdb
import pytest

from scripts.research import main_board_income as signal, replay_main_board_income as study

DAY = date(2025, 12, 30)
BOUNDARY = DAY-signal.YEAR


def event(when, **changes):
    return dict(
        symbol="a", ex_date=when, action_type="cash_dividend", source_name="market", id=1,
        record_date=None, bonus_share_ratio=None, transfer_share_ratio=D(), cash_dividend=D(".12"),
        rights_issue_price=D(), rights_issue_ratio=D(), split_ratio=None,
    ) | changes


def test_days_follow_a_calendar_year_and_include_today_but_no_future():
    d = BOUNDARY+timedelta(days=1)
    mixed = {BOUNDARY: [event(BOUNDARY)], d: [event(d)], DAY: [event(DAY)]}
    result = signal.value("a", DAY, BOUNDARY, mixed, D("6.50"))
    assert result == (Fraction(24, 650), "observed")
    mixed[DAY+timedelta(days=1)] = [event(DAY, action_type="mixed")]
    assert signal.value("a", DAY, BOUNDARY, mixed, D("6.50")) == result
    assert signal.value("a", DAY, d, mixed, D("6.50")) == (None, "short_listing")
    assert signal.value("a", DAY, BOUNDARY, {}, D(11)) == (None, "no_observation")
    with pytest.raises(ValueError, match="close"):
        signal.value("a", DAY, d, mixed, D("NaN"))


@pytest.mark.parametrize("changes", [
    {"cash_dividend": D(0)}, {"action_type": "mixed"}, {"rights_issue_price": D(1)},
    {"split_ratio": D(2)}, {"source_name": " "}, {"record_date": DAY},
])
def test_any_unsupported_day_or_duplicate_disqualifies_the_whole_observation(changes):
    early = DAY-timedelta(days=80)
    rows = {early: [event(early)], DAY: [event(DAY, **changes)]}
    assert signal.value("a", DAY, BOUNDARY, rows, D(12)) == (None, "unsupported_terms")
    rows[DAY] = [event(DAY)]*2
    assert signal.value("a", DAY, BOUNDARY, rows, D(12)) == (None, "ambiguous_day")
    with pytest.raises(ValueError, match="unbound"):
        signal.value("a", DAY, BOUNDARY, {DAY: [event(early)]}, D(12))


def test_frozen_settlement_view_does_not_truncate_older_cash_events():
    with duckdb.connect() as con:
        con.execute("""
            CREATE SCHEMA market;
            CREATE TABLE market.corporate_action AS
              SELECT 'a' symbol, date '2025-01-01' ex_date, 'cash_dividend' action_type,
                     0.12 cash_dividend, 0 bonus_share_ratio, 0 transfer_share_ratio,
                     0 rights_issue_ratio, 0 rights_issue_price, NULL split_ratio,
                     'market' source_name, 1 id, NULL record_date;
            CREATE VIEW actions AS FROM market.corporate_action WHERE ex_date>='2025-04-08'
        """)
        assert not con.execute("FROM actions").fetchall()
        tape = [(DAY, [("a", 1)])]
        rows, sha = signal.read_events(con, tape)
        assert signal.value("a", DAY, BOUNDARY, rows["a"], D(1))[0] == Fraction(12, 100)
        con.execute("UPDATE market.corporate_action SET source_name='other'")
        assert signal.read_events(con, tape)[1] != sha


def test_score_denominator_is_current_real_close_and_dates_are_bound():
    key = "a", DAY
    universe = Row(can_add=lambda *_: True, master={"a": Row(listed=BOUNDARY)})
    bar = Row(
        symbol="a", trade_date=DAY, quality_status="trusted", adjust_type="none",
        is_suspended=False, is_suspect=False, close=D("1.20"),
    )
    inputs = Row(
        quotes={key: bar}, audit=Row(status={key: "normal"}), suspended_days=set(), marks={},
    )
    args = ([(DAY, [("a", 1)])], universe, inputs, {"a": {DAY: [event(DAY)]}})
    values, count, _ = signal.observations(*args)
    assert values[DAY]["a"] == Fraction(1, 10) and count["observed"] == 1
    inputs.marks[key] = bar
    with pytest.raises(ValueError, match="eligible observed"):
        signal.observations(*args)


def test_only_known_new_names_exchange_rank_position_and_rational_ties_are_stable():
    rows = [(s, 1) for s in "abcdefghijk"]
    previous = tuple("abcdef")
    available = {"a": Fraction(1, 20), "g": Fraction(1, 10), "i": Fraction(2, 20)}
    assert signal.select(rows, previous, available) == tuple("abcdefgh")
    available["k"] = Fraction(10**40+1, 10**41)
    assert signal.select(rows, previous, available) == tuple("abcdefhk")
    assert signal.select(rows, (), {}) == tuple("abcdefgh")
    assert signal.select(rows, tuple("efghijk"), available) == tuple("aefghijk")
    weights = dict.fromkeys("aghik", signal.UNIT)
    changed = signal.weight(weights, available)
    assert changed["h"] == signal.UNIT and changed["g"] == changed["i"] == signal.UNIT
    assert changed["k"] == D(19)/128 and changed["a"] == D(13)/128
    assert sum(changed.values()) == sum(weights.values())
    assert signal.weight({}, available) == {}


def test_admission_happens_before_momentum_and_has_independent_memory():
    dates = [DAY+timedelta(days=i) for i in range(61)]
    tape = [(d, [(s, int(s != "i")) for s in "abcdefghi"]) for d in dates]
    scores = dict.fromkeys(dates, {}) | {DAY: {"a": Fraction(1), "i": Fraction(2)}}
    plans = signal.schedules(tape, scores)
    assert plans[DAY]["entry"] == dict.fromkeys("bcdefgh", signal.UNIT)
    assert plans[DAY]["both"] == plans[DAY]["entry"]
    assert len(plans[dates[1]]["entry"]) == 8
    assert plans[dates[-1]]["entry"] == plans[DAY]["entry"]
    assert len(signal.schedules(tape[-1:], scores)[dates[-1]]["entry"]) == 8
    assert plans[DAY] == signal.schedules(tape[:1], scores)[DAY]


def test_summary_uses_valid_pairs_reports_common_and_keeps_unresolved_paths_out():
    def row(gain, dd, cost):
        return dict(
            total=D(gain), drawdown=-D(dd), costs={"friction": cost},
            exposure=D("0.14"), mean_budget=D("0.17"),
        )

    panel = {name: [row(0, k, 2) for k in range(60)] for name in signal.ARMS}
    panel["entry"] = [row(1, k-2, 3) for k in range(60)]
    panel["entry"][0] = panel["entry"][1] = panel["both"][2] = {"blocked": True}
    panel["weight"][0] = row(1, 0, 1)
    out = study.summary(panel)
    assert out["trend"]["p90"] == 53 and out["trend"]["worst"] == 59
    a = out["entry"]
    assert a["completed"] == a["positive"] == a["paired"]["both"] == 58
    assert a["common"]["n"] == 57 and a["paired"]["risk_gain"] == 2
    assert a["paired"]["added_cost"] == a["paired"]["return_gain"] == 1
    assert out["weight"]["paired"]["higher"] == 1 and not out["weight"]["paired"]["both"]
    assert not out["weight"]["common"]["higher"]
    panel["weight"] = [{"blocked": "no fills"}]*60
    assert study.summary(panel)["weight"] == dict(
        completed=0, no_fills=60, paired={"n": 0}, common={"n": 0},
    )
    panel["entry"][2]["exposure"] = D()
    assert study.summary(panel)["entry"]["all_cash"] == 1
    panel["entry"].pop()
    with pytest.raises(ValueError, match="incomplete"):
        study.summary(panel)


def test_partition_carryover_preserves_clock_and_names_including_pending(monkeypatch):
    days = [DAY+timedelta(days=i) for i in range(2210)]
    replay = study.Replay([(d, [("a", 1)]) for d in days])
    monkeypatch.setattr(signal, "read_events", lambda *_: ({}, "events"))
    monkeypatch.setattr(
        signal, "observations",
        lambda tape, *_: ({d: {} for d, _ in tape}, Counter(absent=len(tape)), "values"),
    )
    monkeypatch.setattr(study.suspended, "sources", lambda *_: Row(sha256="ok"))
    monkeypatch.setattr(study.experiment, "accounts", lambda *_: {"key": Row(n=0)})
    expected = []

    def advance(con, market, facts, states, plans, block, elapsed):
        item = states["key"]
        assert elapsed == item.n
        assert list(plans[60, 0])[elapsed:] == block
        if not item.n:
            expected.append(days.index(block[0]))
        item.n += len(block)

    def finish(number, sessions, states):
        start = 50+(number-1)*240
        assert sessions == days[start:start+240] and states["key"].n == 240
        return number

    monkeypatch.setattr(study, "advance_accounts", advance)
    monkeypatch.setattr(study, "window_summary", finish)
    for stop in (600, 1200, 1560, 1970, 2210):
        replay.advance(None, (None,), None, days[replay.elapsed:stop], "ok")
        assert replay.full["key"].n == stop
        assert list(replay.requested().values()) == [*replay.full.values(), *replay.active.values()]
    assert expected == [0, *range(50, 2210, 240)]
    assert replay.fresh == list(range(1, 10)) and replay.latest["key"].n == 240
    assert not replay.active and set(replay.plans) == set(expected)
    with pytest.raises(ValueError, match="date gap"):
        replay.advance(None, (None,), None, days[-10:], "ok")


def test_detects_changed_events_at_partition_close(monkeypatch):
    replay = study.Replay([(DAY, [("a", 1)])])
    evidence = iter(["before", "after"])
    monkeypatch.setattr(signal, "read_events", lambda *_: ({}, next(evidence)))
    monkeypatch.setattr(
        signal, "observations", lambda *_: ({DAY: {}}, Counter(absent=1), "values"),
    )
    monkeypatch.setattr(study.suspended, "sources", lambda *_: Row(sha256="ok"))
    monkeypatch.setattr(study.experiment, "accounts", lambda *_: {"key": None})
    monkeypatch.setattr(study, "advance_accounts", lambda *_: None)
    with pytest.raises(ValueError, match="source changed"):
        replay.advance(None, (None,), None, [DAY], "ok")


def test_actual_clock_uses_local_day_and_keeps_account_audit_without_legacy_export():
    days = [DAY+timedelta(days=i) for i in range(100)]
    plans = {(60, 0): {d: {"entry": {"a": i}} for i, d in enumerate(days)}}
    observed = []

    def step(con, market, sessions, weights, facts, *, observe=False):
        assert not observe and sessions == days[62:] and facts == "facts"
        observed.append(weights)

    states = {(60, i, "entry", "base"): Row(step=step) for i in [0, 4, 17, 40]}
    study.advance_accounts(None, None, "facts", states, plans, days[62:], 62)
    assert observed == [{}, {days[64]: {"a": 64}}, {days[77]: {"a": 77}}, {}]


def test_last_window_reproduction_uses_all_paths_including_blocks_and_a_separate_control_hash():
    sessions = [DAY+timedelta(days=i) for i in range(240)]
    panel, control = {}, []
    for name in signal.ARMS:
        for i in range(60):
            for mode in study.experiment.MODES:
                key = 60, i, name, mode
                record = {"blocked": "no fills"}
                panel[key] = Row(outcome=lambda *_, r=record: r)
                if name == "trend":
                    control.append((key, study.replay.digest(record)))
    first = study.window_summary(9, sessions, panel)
    assert first["trend_sha256"] == study.replay.digest(sorted(control))
    assert first["scenarios"]["base"]["entry"]["no_fills"] == 60
    panel[60, 50, "both", "stress"] = Row(outcome=lambda *_: {"blocked": "unknown"})
    second = study.window_summary(9, sessions, panel)
    assert first["rows_sha256"] != second["rows_sha256"]
    assert first["trend_sha256"] == second["trend_sha256"]
    panel[60, 50, "both", "stress"] = Row(outcome=lambda *_: {})
    with pytest.raises(ValueError, match="ambiguous"):
        study.window_summary(9, sessions, panel)


def test_one_lot_and_buy_permission_still_bind_after_a_window_boundary(monkeypatch):
    from tests import test_main_board_account as fixture

    sessions = [DAY+timedelta(days=i) for i in range(240)]
    monkeypatch.setattr(fixture, "DAYS", sessions)
    tape = [(d, [(fixture.S, int(i < 60))]) for i, d in enumerate(sessions)]
    scores = {d: {fixture.S: Fraction(1, 20)} for d in sessions}
    plans = {(60, 0): signal.schedules(tape, scores)}
    weights = study.paired.scheduled(plans, 60, 0, "both", sessions, 0)
    kwargs = dict(factory=study.paired.Account)
    _, before = fixture.simulated(weights, **kwargs)
    first, marked = fixture.simulated(weights, split=1, **kwargs)
    assert before == marked and marked["costs"]["commission"] == 10
    assert [(t.trade_date, t.quantity) for t in first.book.trades] == [
        (sessions[1], 600), (sessions[61], 600),
    ]
    for change in ({"price": 63}, {"statuses": {sessions[1]: "st"}}):
        unused, blocked = fixture.simulated(weights, split=1, **change, **kwargs)
        assert blocked["blocked"] == "no fills" and unused.book.cash == 50000
    _, cash = fixture.simulated(dict.fromkeys(weights, {}), split=1, **kwargs)
    assert cash["trades"] == 0 and cash["flat_days"] == 240 and cash["final"] == 50000
