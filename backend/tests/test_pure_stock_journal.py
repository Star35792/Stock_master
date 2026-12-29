"""Closed synthetic accounts. Do not read archives, a live database or market data."""

import json
from collections import Counter
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D
from fractions import Fraction
from types import SimpleNamespace as Row

import pytest

from scripts.research import pure_stock_journal as checks, replay_pure_stock as replay
from tests.test_compare_pure_stock import BASE, _data
from tests.test_mixed_cash_account import DAYS, S, environment

T = "600001.SH"
orders = checks.orders


class Close(dict):
    def __init__(self, picks=(), trends=(D(".03"), D(".06")), cash=None):
        super().__init__(income=picks, value=picks)
        self.trends = {S: trends}
        self.watch = {S: Row(annual_cash=cash)}


def _launch(name="exit_break", *, stress=False, when=2, defer=False, delay=0):
    batch = environment()
    batch.policy.bands = {key: ("inferred_pre_close", D(11), D(9)) for key in batch.inputs.quotes}
    batch.inputs.quotes[S, DAYS[3]].open = D(9)
    book = replay.Book(
        checks.ledger.Setup(name, 60, delay, False, stress), batch.funds, trace=True,
    )
    menus = {}
    for i, day in enumerate(DAYS):
        picks = (Row(symbol=S, industry="bank"),) if i == delay else ()
        trends = (D("-.01"), D("-.02")) if i == when else (D(".1"), D(".2"))
        cash = (D("1"), D("2"), D(".5") if i == when else D("3"))
        menu = menus[day] = Row(day=day, close=Close(picks, trends, cash))
        market = batch.day(day)
        if i == when and defer:
            market._limits[S] = None, None
        book.step(market, {name: menu})
    row = replay.encoded(book.outcome(DAYS))
    return row, checks._Period(DAYS, menus)


@pytest.mark.parametrize("name", ["exit_slow", "exit_break", "exit_value_cut"])
@pytest.mark.parametrize("stress", [False, True])
def test_real_book_signed_execution_rejections_resubmissions_and_trace(name, stress):
    row, period = _launch(name, stress=stress)
    snapshot = deepcopy(row)
    counts, rejected, sold = checks._account(row, period)
    reason = row["journal"]["exits"][0]["reason"]
    assert counts[reason]["signals"] == counts[reason]["fills"] == 1
    assert counts[reason]["orders"] == counts[reason]["retries"] + 1
    assert rejected["limit_down"] == 1
    assert len(sold[reason]) == 1
    assert row["trace"]["fills"][-1][3] < 0 and snapshot == row


@pytest.mark.parametrize("defer", [True, False])
def test_unresolved_is_not_filled_or_used_as_a_forward_return(defer):
    row, period = _launch(when=len(DAYS) - 1, defer=defer)
    counts, _, sold = checks._account(row, period)
    c = counts["break"]
    assert c["unresolved"] == 1 and not c["fills"] and not sold
    assert c["deferred"] == c["never_sent"] == int(defer)
    assert c["pending"] == int(not defer)


def test_deferral_then_order_and_next_open():
    row, period = _launch(defer=True)
    counts, _, _ = checks._account(row, period)
    assert counts["break"]["deferred"] == 1
    assert counts["break"]["fills"] == 1


@pytest.mark.parametrize("damage", [
    "quantity", "price", "reject", "order_gap", "evidence", "filled", "date", "reason",
    "execution", "fee", "missing_signal", "unknown_evidence", "attempt_count", "early_entry",
])
def test_row_corruption_is_not_a_valid_account(damage):
    row, period = _launch()
    event = row["journal"]["exits"][0]
    if damage == "quantity":
        event["orders"][-1][1] *= -1
    elif damage == "price":
        event["filled"][1] = "11"
    elif damage == "reject":
        event["orders"][0][-1] = "inferred_pre_close"
    elif damage == "order_gap":
        event["orders"].pop(0)
    elif damage == "evidence":
        event["evidence"]["m20"] = "0.3"
    elif damage == "filled":
        event["filled"] = None
    elif damage == "date":
        event["orders"][0][3] = event["signal"]
    elif damage == "reason":
        event["reason"] = "slow"
    elif damage == "execution":
        row["execution_sha256"] = "0" * 64
    elif damage == "fee":
        row["fees"]["impact"] = "0"
    elif damage == "missing_signal":
        row["journal"]["exits"] = []
    elif damage == "unknown_evidence":
        event["evidence"]["extra"] = 0
    elif damage == "attempt_count":
        row["audit"]["exit_orders"] += 1
    elif damage == "early_entry":
        row["offset"] = 3
    with pytest.raises(ValueError):
        checks._account(row, period)


def test_hold_controls_and_window_reset():
    row, period = _launch("exit_hold")
    assert not checks._account(row, period)[0]
    with pytest.raises(ValueError, match="window"):
        period.at(str(DAYS[0] - timedelta(days=1)))
    with pytest.raises(ValueError, match="missing required"):
        checks._account({**row, "name": "exit_break"}, period)


@pytest.mark.parametrize("name", ["exit_full", "exit_thesis"])
@pytest.mark.parametrize("stress", [False, True])
def test_reprice_actual_candidate_proof_and_distinguish_full_principal(name, stress):
    close = Close((Row(symbol=T, industry="bank"),))
    close.watch = {
        S: Row(
            conservative=Fraction(3, 100), peer_yield=Fraction(4, 100),
            annual_cash=(D(".30"),) * 3, industry="bank",
        ),
        T: Row(
            conservative=Fraction(10, 100), peer_yield=Fraction(4, 100),
            annual_cash=(D(".50"),) * 3, industry="bank",
        ),
    }
    held = {S: (1, 500), **{f"600{i:03d}.SH": (1, 100) for i in range(2, 9)}}
    lots = {S: [Row(quantity=500, acquired=DAYS[1], per_share=D(".10"))]}
    book = Row(
        holdings={s: n for s, (_, n) in held.items()}, prices={S: D("10")},
        setup=Row(stress=stress, name=name), tariffs=orders.HUAXIN,
        stocks=Row(tax=Row(lots=lots)),
    )
    market = Row(day=DAYS[2], mark=lambda s: D(5), reservation=lambda s: (D("5.5"), D(9)))
    _, proof = checks.signals._alternative(book, market, D(50000), close, S, T, D(7000))
    proof = replay.encoded(proof)
    row = dict(name=name, stress=stress, grants=0)
    checks._replacement(row, close, DAYS[2], S, proof, held)
    for key, value in {
        "sale_cost": "0", "buy_cost": "0", "quantity": 51, "principal": "9000",
        "incremental": "0", "candidate": S, "new_y": "1/20", "latent_tax": "-1",
    }.items():
        with pytest.raises(ValueError):
            checks._replacement(row, close, DAYS[2], S, {**proof, key: value}, held)


def test_whole_lots_can_destroy_a_profitable_spread_on_same_principal():
    close = Row(watch={
        S: Row(conservative=Fraction(5, 100), peer_yield=Fraction(55, 1000), industry="bank"),
        T: Row(conservative=Fraction(58, 1000)),
    })
    # At a 22 CNY reservation, only 200 new shares fit. Applying the higher
    # yield to 4,000 CNY cannot replenish the old 6,000 CNY of yielding capital.
    lots = {S: [Row(quantity=1000, acquired=DAYS[1], per_share=D("0"))]}
    book = Row(
        holdings={S: 1000}, prices={S: D(6)}, setup=Row(stress=False, name="exit_thesis"),
        tariffs=orders.HUAXIN, stocks=Row(tax=Row(lots=lots)),
    )
    market = Row(day=DAYS[2], mark=lambda s: D(20), reservation=lambda s: (D(22), D(5)))
    args = book, market, D(50000), close, S, T, D(6250)
    net, proof = checks.signals._alternative(*args)
    assert net > 0 and proof["quantity"] == 200 and proof["incremental"] == 32
    book.setup.name = "exit_full"
    assert checks.signals._alternative(*args) is None


def test_first_filled_batch_only_and_no_credit_across_another_exit():
    days = list(map(str, DAYS))
    period = checks._Period(DAYS, {d: Row(close=Close()) for d in DAYS})
    replace = dict(reason="replace", filled=[days[3], "10"], evidence=dict(candidate=T))

    def check(events, entries):
        counts = Counter()
        checks._reinvest(events, entries, period, counts)
        return counts

    first = [days[3], days[4], "600009.SH", 100, "10"]
    target = [days[3], days[4], T, 100, "10"]
    late = [days[5], days[6], T, 100, "10"]
    assert check([replace], [first, target]) == Counter(target_bought=1)
    assert check([replace], [first, late]) == Counter(other_bought=1)
    assert check([replace], [[days[2], days[3], T, 100, "10"]]) == Counter(not_bought=1)
    next_exit = dict(reason="cut", signal=days[4])
    assert check([replace, next_exit], [late]) == Counter(intervening_exit=1, not_bought=1)
    assert check([replace, next_exit], [target]) == Counter(target_bought=1)


def test_after_close_deduplicates_overlapping_offsets_and_keeps_zero_missing_and_end():
    dates = [DAYS[0] + timedelta(days=i) for i in range(80)]
    menus = {d: Row(close=Close(trends=(D(0), D("-.1")))) for d in dates}
    menus[dates[21]].close.trends[S] = D("-.2"), None
    menus[dates[22]].close.trends[S] = None, None
    period = checks._Period(dates, menus)
    sold = {(0, S), (1, S), (2, S), (67, S)}
    checked = ({"slow": Counter(signals=4, fills=4)}, Counter(), {"slow": sold})
    rows = [(dict(offset=i, audit={}), checked) for i in (0, 3)] + [(dict(blocked="rights"), None)]
    info = checks._layer(period, rows, False, False)
    assert info["complete"] == 2 and info["blocked"] == 1 and info["total"]["fills"] == 8
    assert info["total"]["after"]["20"] == dict(
        unique_sales=4, observed=2, unknown=1, too_late=1, down=1, median=D("-.1"),
        down_share=D(".5"),
    )
    assert info["by_reason"]["slow"]["after"]["60"]["down_share"] == 1


def _empty_result(monkeypatch):
    """The public audit contract with a cash-only daily arm and seven independent clocks."""
    result = _data(monkeypatch, ("old", BASE, "exit_daily"))
    days = [date(2021, 1, 1) + timedelta(days=i) for i in range(1440)]
    close = checks.selection.Close(
        dict.fromkeys(checks.selection.ARMS, ()), {}, {}, 0, 0, 0, "a" * 64,
    )
    menus = {d: Row(day=d, close=close) for d in days}
    panel = checks.selection.evidence(days, dict.fromkeys(days, close))
    result["rules"].update(
        primary="exit_daily", signal_primary="exit_daily",
        panel=panel, panel_sha256=checks.selection.digest(panel),
    )
    result["data"]["common_calendar"] = panel["calendar"]
    monkeypatch.setattr(checks.report.panel, "INPUT_SHA", checks.costs.digest(result["data"]))
    empty = checks.costs.digest([])
    for w, window in enumerate([result["continuous"], *result["windows"]]):
        subset = days if w == 0 else days[(w - 1) * 240:w * 240]
        window.update(
            start=str(subset[0]), end=str(subset[-1]), sessions=len(subset),
            calendar_sha256=checks.costs.digest(list(map(str, subset))),
        )
        for row in window["accounts"]:
            row["first_signal"] = str(subset[row["offset"]])
            if row["name"] != "exit_daily":
                continue
            age = len(subset) - row["offset"]
            row.update(
                calendar_days=len(subset) - 1, trades=0, turnover="0", final="50000",
                stock_pnl="0", friction="0", fees=dict.fromkeys(checks.ledger.FEES, "0"),
                stock_exposure="0", exposure="0", cagr="0", total="0", drawdown="0",
                sharpe=None, stock_gross="0", tax="0", pending_tax="0", grants=0,
                audit=dict(
                    decisions=len(subset[row["offset"]::row["interval"]]),
                    signal_closes=age, entry_closes=age,
                ),
                execution_sha256=empty, holdings_sha256=empty, journal=dict(entries=[], exits=[]),
            )
            if row["offset"] == 3 and not row["supplemental"] and not row["stress"]:
                keep = {k: row[k] for k in checks.report.rights.KEYS}
                row.clear()
                row.update(**keep, blocked="unsettled dividend", completed_closes=12)
    return result, menus


def test_full_audit_empty_paths_separate_windows_clocks_and_exclude_interruptions(monkeypatch):
    result, menus = _empty_result(monkeypatch)
    output = checks.audit(result, menus)
    json.dumps(output, default=str, allow_nan=False)
    assert len(output["windows"]) == 6
    assert output["continuous"]["groups"]["exit_daily"] == {
        "complete": 158, "blocked": 2, "daily_pairs": 79, "identical_interruptions": 1,
    }
    assert all(span["sessions"] == 240 for span in output["windows"])
    assert [a["complete"] for a in output["groups"]["exit_daily"]] == [19, 20, 20, 20]
    assert 3 not in output["groups"]["exit_daily"][0]["offsets"]
    assert output["groups"]["exit_daily"][0]["total"]["after"]["60"]["median"] is None
    active = next(r for r in result["windows"][1]["accounts"] if r["name"] == "exit_daily")
    active["equity_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="economic paths"):
        checks.audit(result, menus)
    del active["equity_sha256"]
    active["first_signal"] = str(next(iter(menus)))
    with pytest.raises(ValueError, match="start shifted"):
        checks.audit(result, menus)
