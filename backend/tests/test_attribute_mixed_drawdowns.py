"""Synthetic close ledgers and archive handshakes. No external market or database."""

import gzip
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path

import pytest

from scripts.research import attribute_mixed_drawdowns as draw

DAYS = [f"2023-09-{v:02}" for v in (4, 5, 6, 7, 8, 11)]


def _sign(row):
    trace = row["trace"]
    row.update(
        fills_sha256=draw.digest(trace["fills"]),
        equity_sha256=draw.digest([r[1] for r in trace["daily"]]),
        stock_actions=draw.digest(trace["stock"]), fund_actions=draw.digest(trace["fund"]),
    )
    return row


def example(end=250):
    daily = [
        [DAYS[0], "50000", "50000", "0", "0", "0"],
        [DAYS[1], "50032.24", "48888.24", "1040", "104", "0"],
        [DAYS[2], "49988.24", "48898.24", "990", "90", "10"],
        [DAYS[3], "49883.43", "49789.43", "0", "84", "10"],
        [DAYS[4], "49889.43", "49799.43", "0", "90", "0"],
        [DAYS[5], str(D("49799.43")+end), "49799.43", "0", str(end), "0"],
    ]
    stock, etf = "601398.SH", "512800.SH"
    fills = [
        [DAYS[0], DAYS[1], stock, 100, "10.00", "10.00", "6.51", "-1006.51", "48993.49", "", False],
        [DAYS[0], DAYS[1], etf, 100, "1.001", "1.001", "5.15", "-105.25", "48888.24", "", False],
        [DAYS[2], DAYS[3], stock, -100, "9.00", "9.00", "6.81", "893.19", "49791.43", "", False],
    ]
    trace = dict(
        daily=daily, fills=fills,
        stock=dict(
            net_cash="8", receivable="0", tax_debited="2", cash_paid="10",
            tax=dict(pending_tax="0"),
        ),
        fund=dict(cash_events=1, cash_paid="10", receivable="0", examples=[dict(
            symbol=etf, record=DAYS[1], ex=DAYS[2], payment_due=DAYS[4], amount="10",
            kind="cash_dividend",
        )]),
    )
    fees = dict(
        commission="15", stamp_duty="0.45", transfer_fee="0.02", impact="3",
        handling_fee="0", supervision_fee="0",
    )
    metrics = draw.metrics.summarize(
        list(map(date.fromisoformat, DAYS)), [D(r[1]) for r in daily],
        [D(r[3])+D(r[4]) for r in daily],
    )
    return _sign(dict(
        name="inc_combo", interval=60, offset=0, stress=False, supplemental=False,
        first_signal=DAYS[0], trace=trace, trades=3, cash=daily[-1][2], fees=fees,
        friction="18.47", stock_gross="10", tax="2", pending_tax="0", fund_paid="10",
        stock_pnl="-105.32", fund_pnl=str(D(end)-D("95.25")), **metrics,
    ))


def test_both_legs_cross_distribution_and_settlement_without_double_counting():
    row = example()
    plan = deepcopy(row)
    result = draw._episode(row, DAYS)
    assert row == plan
    assert result["status"] == "recovered"
    assert result["full"]["net"] == D("49.43")
    assert result["full"]["stock_friction"] == D("13.32")
    assert result["full"]["fund_friction"] == D("5.15")
    fall = result["fall"]
    assert (fall["start"], fall["end"], fall["sessions"]) == (DAYS[1], DAYS[3], 2)
    assert fall["stock_net_cash_income"] == 8 and fall["fund_dividend"] == 10
    assert fall["stock_pnl"] == D("-138.81") and fall["fund_pnl"] == -10
    assert fall["net"] == D("-148.81") and fall["stock_friction"] == D("6.81")
    assert result["rebound"]["net"] == result["rebound"]["fund_pnl"] == 166
    assert result["rebound"]["fund_dividend"] == 0


def test_unrecovered_ends_at_last_close_and_is_censored_in_summary():
    row = example(100)
    result = draw._episode(row, DAYS)
    assert result["recovery_date"] is None and result["status"] == "unrecovered"
    assert result["rebound"]["end"] == DAYS[-1] and result["rebound"]["net"] == 16
    index = {d: i for i, d in enumerate(DAYS)}
    status = draw._summary([dict(row, stock_exposure="0.1", fund_exposure="0.2")], index)
    assert status["unrecovered"] == 1 and status["median_recovery_sessions"] is None
    assert status["median_censored_sessions"] == 2


@pytest.mark.parametrize("fault", (
    "unknown_due", "stock_claim", "sum_mismatch", "payment", "truncated_dividend",
    "non_adjacent", "off_tick", "cost", "bad_price", "trajectory", "peak", "bad_fee",
))
def test_incomplete_or_mismatched_evidence_stops_attribution(fault):
    r = example()
    t = r["trace"]
    if fault == "unknown_due":
        # Balanced NAV, but one yuan of the combined receivable has no ETF explanation.
        t["daily"][2][2] = "48897.24"
        t["daily"][2][5] = "11"
    elif fault == "stock_claim":
        t["stock"]["receivable"] = "1"
    elif fault == "sum_mismatch":
        r["stock_pnl"] = "110"
    elif fault == "payment":
        t["fund"]["examples"][0]["payment_due"] = DAYS[3]
    elif fault == "truncated_dividend":
        t["fund"]["cash_events"] += 1
    elif fault == "non_adjacent":
        t["fills"][-1][0] = DAYS[1]
    elif fault == "off_tick":
        t["fills"][1][5] = "1.0011"
    elif fault == "cost":
        t["fills"][-1][6] = "6.82"
    elif fault == "bad_price":
        t["fills"][0][4] = "9.99"
    elif fault == "trajectory":
        t["daily"][1][4] = "105"
    elif fault == "peak":
        r["peak_date"] = DAYS[0]
    elif fault == "bad_fee":
        r["fees"]["stamp_duty"] = "0.90"
    with pytest.raises(ValueError):
        draw._episode(_sign(r), DAYS)


def test_only_exact_failure_is_replaced_in_a_separate_view():
    day, symbol = DAYS[3], "600030.SH"
    failed = dict(
        name="old", interval=60, offset=0, stress=False, supplemental=False,
        first_signal=DAYS[0], completed_closes=3,
        blocked=f"unsupported held action for {symbol} on {day}",
    )
    new = {k: failed[k] for k in draw.KEYS}
    new["declined"] = 2
    terms = dict(kind="verified_non_subscription", held=200, added=0, cash_effect="0")
    declines = [
        dict(day=day, symbol=symbol, **terms), dict(day=DAYS[-1], symbol="601916.SH", **terms),
    ]
    link = dict(original=failed, outcome=new, ages=[3, 5], verified_declines=declines)
    source = [failed, dict(failed, stress=True)]
    before = deepcopy(source)
    assert draw._scenario(source, [link], DAYS) == [new, source[1]]
    assert source == before
    for mutations in (
        [link, link], [dict(link, original=dict(failed, completed_closes=2))],
        [dict(link, ages=[3, 3])], [dict(link, outcome=dict(new, stress=True))],
        [dict(link, outcome=dict(new, declined=1))],
        [dict(link, verified_declines=[declines[0], dict(declines[-1], added=3)])],
        [dict(link, verified_declines=[declines[0], dict(declines[-1], held=0)])],
        [dict(link, outcome=dict(new, completed_closes=5, blocked="other"))],
    ):
        with pytest.raises(ValueError):
            draw._scenario(source, mutations, DAYS)


def test_common_means_all_three_arms_and_both_fees_not_modulo_cadence():
    template = example()
    rows = [
        dict(template, interval=20, name=n, stress=f, offset=i, stock_exposure="0.1",
             fund_exposure="0.2")
        for n in draw.NAMES for f in draw.pairs.FLAGS for i in draw.pairs.OFFSETS
    ]
    rows[0]["blocked"] = "first failure"
    rows[-1]["blocked"] = "second failure"
    status = draw._cohort(rows, DAYS, 20)
    assert status["planned"] == 20 and status["common_offsets"] == list(range(3, 57, 3))
    for layer in status["layers"]:
        assert layer["comparisons"]["inc_combo_minus_old"]["paired"] == 18
        assert all(g["common"]["completed"] == 18 for g in layer["groups"].values())
    assert status["layers"][0]["groups"]["inc_stocks"]["all_completed"]["completed"] == 20
    assert status["layers"][1]["groups"]["inc_combo"]["all_completed"]["completed"] == 19
    for r in rows:
        if r["name"] == "inc_combo":
            r["blocked"] = "all"
    absent = draw._cohort(rows, DAYS, 20)["layers"][0]
    assert absent["comparisons"]["inc_combo_minus_old"]["median_delta"]["total"] is None
    assert absent["groups"]["inc_stocks"]["common"]["worst"] is None


def test_pins_both_gzip_and_json_bytes(monkeypatch):
    data = gzip.compress(b'{"checked":true}')
    monkeypatch.setattr(Path, "read_bytes", lambda _: data)
    filename = Path("unused")
    packed = sha256(data).hexdigest()
    body = sha256(gzip.decompress(data)).hexdigest()
    assert draw._load(filename, ("x", packed, body)) == {"checked": True}
    for pair in (("x", "", body), ("x", packed, "")):
        with pytest.raises(ValueError):
            draw._load(filename, pair)
