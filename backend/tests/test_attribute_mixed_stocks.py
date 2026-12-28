import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from itertools import product
from types import SimpleNamespace as Row

import pytest

from scripts.research import attribute_mixed_stocks as a
from tests import test_mixed_cash_account as sample


def _decoded(value):
    return json.loads(json.dumps(value, default=str))


def _observe(row, batch, candidates):
    observer = a.Observer(row, batch.funds)
    for i, day in enumerate(batch.days):
        observer.step(batch.day(day), candidates(i))
    return observer


def test_cross_year_sale_moves_only_the_daily_result_into_the_new_label(monkeypatch):
    days = sample.DAYS
    monkeypatch.setattr(a, "START", days[1])
    monkeypatch.setattr(a, "END", days[21])
    monkeypatch.setattr(a, "WATCH", (sample.S,))
    batch = sample.environment(ex=19)
    for day in days[5:]:
        batch.inputs.industries[day][sample.S] = "other"
    book = a.ledger.Book(a.ledger.Setup("blend", 20, 0, False, False), batch.funds, trace=True)

    def candidates(i):
        return {"blend": sample.PICKS if not i else []}

    for i, d in enumerate(days):
        book.step(batch.day(d), candidates(i))
    archived = _decoded(book.outcome(days))
    obs = _observe(archived, batch, candidates)
    result = obs.report(days)
    assert result["stock_pnl"] == D("12.40") == D(archived["stock_pnl"])
    h = result["h1"]
    assert h["stock_pnl"] == D("24.95")
    assert h["stock_contribution"] == D("24.95")/book.equity[1]
    assert h["total"]["buys"] == 0 and h["total"]["sales"] == 5000
    assert h["total"]["friction"] == D("15.05")  # The entry fee belongs to the base close.
    assert h["total"]["dividends"] == 50 and h["total"]["tax"] == 10
    assert h["by_industry"]["bank"]["pnl"] == 50
    assert h["by_industry"]["other"]["pnl"] == D("-25.05")
    sym = h["by_symbol"][sample.S]
    assert sym["opening"] == 5000 and sym["closing"] == 0
    assert sym["opening_shares"] == 500 and sym["closing_shares"] == 0
    assert sym["labels"] == ["bank", "other"]
    assert sym["days_held"] == 19 and sym["pnl"] == h["watch"]["pnl"]
    assert sample.F not in h["by_symbol"]
    obs.expected = a.digest({**archived, "orders_sha256": "different"})
    with pytest.raises(ValueError, match="trace"):
        obs.report(days)


def test_carry_cash_only_once_and_charge_each_sale_to_its_own_symbol():
    x, y = a.WATCH[:2]
    tax = a.CashDividendTaxLedger()
    tax.close(date(2025, 10, 1), buys={x: 100})
    tax.close(date(2025, 12, 1), buys={y: 100})
    item = tax.close(date(2025, 12, 2), dividends={x: D(".1"), y: D(".2")})
    paid, debit, waiting = a._payments(item, {}, {x})
    assert paid == {y: 20} and not debit and waiting == {x: 10}
    with pytest.raises(ValueError, match="dividend"):
        a._payments(item, waiting, {x})
    item = tax.close(date(2025, 12, 3))
    paid, debit, waiting = a._payments(item, waiting, set())
    assert paid == {x: 10} and not debit and not waiting
    item = tax.close(date(2025, 12, 4), sells={x: 100, y: 100})
    paid, debit, waiting = a._payments(item, waiting, set())
    assert not paid and not waiting and debit == {x: 1, y: 4}
    with pytest.raises(ValueError, match="FIFO"):
        a._payments(replace(item, lines=item.lines[:1]), {}, set())


def test_relabelled_joint_exposure_uses_simultaneous_closes_including_empty_days():
    x, y = a.WATCH[:2]
    d = date(2026, 1, 5)
    later = d+timedelta(days=1)
    points = [
        a.Point(d, x, "one", 0, 100, D(), D(2000), D(1900), D(), D(5), D(), D(), D(5000)),
        a.Point(d, y, "two", 0, 100, D(), D(1000), D(1100), D(), D(5), D(), D(), D(5000)),
        a.Point(later, x, "one", 100, 0, D(2000), D(), D(), D(2000), D(5), D(), D(), D(6000)),
        a.Point(later, y, "two", 100, 100, D(1000), D(3000), D(), D(), D(), D(), D(), D(6000)),
    ]
    report = a._stats(points, 3)
    assert report["pnl"] == 1985
    assert report["exposure"] == D("1.1")/3
    assert report["peak_exposure"] == D(".6") and report["peak_date"] == d
    assert report["peak_members"] == {x: "one", y: "two"}
    assert report["max_held"] == report["max_labels"] == report["days_held"] == 2


def _matrix(monkeypatch):
    days = [a.START-timedelta(days=1), a.START]
    days += [a.START+timedelta(days=i) for i in range(1, 116)]
    days += [a.END+timedelta(days=i) for i in range(122)]
    days += [date(2026, 12, 25)]
    monkeypatch.setattr(sample, "DAYS", days)
    monkeypatch.setattr(sample, "S", a.WATCH[0])
    batch = sample.environment()
    for day in days[5:]:
        batch.inputs.industries[day][sample.S] = "other"
    tape = {
        d: (
            [[sample.S, "bank", 1, "1"]] if not i else [],
            {k: [0] if k == "old" and not i else [] for k in a.ranks.STOCKS},
        ) for i, d in enumerate(days)
    }
    calls = []
    h = Row(
        days=days, proof={"synthetic": True}, funds=batch.funds, tape=tape,
        panel={d: {} for d in days}, verify_derived=lambda: calls.append("before"),
        verify=lambda: calls.append("after"),
    )

    def batches(history, required, *, start):
        assert history is h and start == days[0]
        calls.append("market")
        for block in (days[:10], days[10:]):
            assert set(a.WATCH) <= required()
            yield replace(batch, days=block)

    monkeypatch.setattr(a.venue, "batches", batches)
    books = [
        a.ledger.Book(a.ledger.Setup(k, period, 0, supp, False), batch.funds, trace=True)
        for k, period, supp in product(sorted(a.ranks.NAMES), (20, 60), (False, True))
    ]
    for d in days:
        session = batch.day(d)
        candidates = a.ranks.queues(*tape[d], {})
        for book in books:
            book.step(session, candidates)
    rows = _decoded([b.outcome(days) for b in books])
    monkeypatch.setattr(a, "ROWS_SHA", a.digest(rows))
    monkeypatch.setattr(a, "INPUT_SHA", a.digest(h.proof))
    monkeypatch.setattr(a, "CALENDAR", a.digest(days))
    return h, rows, calls


def test_one_market_pass_all_archived_representatives_and_no_refitting(monkeypatch):
    h, rows, calls = _matrix(monkeypatch)
    result = a.analyze(h, rows[::-1])
    assert calls == ["before", "market", "after"]
    assert len(result["accounts"]) == len(rows) == 44
    for archived, row in zip(rows, result["accounts"], strict=True):
        assert row["stock_pnl"] == D(archived["stock_pnl"])
        assert row["h1"]["sessions"] == 116
        if row["name"] != "old":
            assert not row["h1"]["by_symbol"] and not row["h1"]["by_industry"]
            assert row["h1"]["watch"]["peak_date"] is None
        else:
            assert row["h1"]["watch"]["pnl"] == row["h1"]["stock_pnl"]
    assert [r["sessions"] for r in result["watch_labels"][sample.S]] == [5, 235]
    assert result["watch_labels"][a.WATCH[1]][0]["industry"] == a.venue.UNKNOWN
    for wrong in (
        rows[:-1], [*rows[:-1], rows[0]], [{**rows[0], "offset": 1}, *rows[1:]],
        [{**rows[0], "stress": True}, *rows[1:]], [{**rows[0], "stock_pnl": "1"}, *rows[1:]],
    ):
        with pytest.raises(ValueError):
            a.analyze(h, wrong)
    assert calls.count("market") == 1
    h.days = h.days[1:]
    with pytest.raises(ValueError, match="market"):
        a.analyze(h, rows)
