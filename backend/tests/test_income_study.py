"""Run all candidate paths on synthetic sessions and verify archive failure modes."""

from collections import defaultdict
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import income_study as study
from tests.test_income_holdings import DAYS, SYMBOLS, _book


def _run(name, *, reject=False, offset=0, design=study.BREADTH):
    _, batch = _book(offset=offset)
    cfg = study.audit.study.ledger.Setup(name, 60, offset, False, False)
    books = study.Books(design)
    book = books(cfg, batch.funds, trace=False)
    if reject:
        batch.inputs.quotes[SYMBOLS[0], DAYS[1]].open = D(11)
    for day in DAYS:
        market = batch.day(day)
        picks = tuple(Row(symbol=s, industry=market.industry(s)) for s in SYMBOLS)
        watch = {
            s: Row(vol_rank=2 * i, liq_rank=2 * i, yield_rank=2 * i, yield_score=1)
            for i, s in enumerate(SYMBOLS)
        }
        close = study.selection.Close(
            {"income": picks}, {}, watch, len(picks), len(picks), 0, "synthetic"
        )
        book.step(market, {name: Row(day=day, close=close)})
    row = book.outcome(DAYS)
    note = books.observations[str(DAYS[0]), str(DAYS[-1])][cfg]
    return book, row, note


@pytest.mark.parametrize("name", (study.HOLD, *study.BREADTH.arms))
def test_each_book_records_post_fill_risk_and_a_reconciled_price_path(name):
    book, row, note = _run(name)
    assert not row.get("blocked")
    seats = book.active.budget.seats
    assert len(note["stocks"]) == len(book.holdings) == seats
    assert note["risk"]["mean_count"] == seats
    assert note["risk"]["held_days"] == len(DAYS) - 1
    assert not note["rejected"] and not note["pending"]
    assert sum(x["net"] for x in note["stocks"].values()) == row["stock_pnl"]
    with pytest.raises(ValueError, match="repeated"):
        book.outcome(DAYS)


def test_rejected_order_and_unopened_final_signal_are_not_fills():
    _, row, note = _run(study.breadth.FULL, reject=True)
    assert len(note["rejected"]) == 1 and note["rejected"][0][-1] == "limit_up"
    assert row["trades"] == 5 and row["audit"]["orders"] == 6
    _, row, note = _run(study.breadth.THREE, offset=len(DAYS) - 1)
    assert row["trades"] == 0 and row["pending"] == len(note["pending"]) == 3
    assert note["risk"]["mean_count"] is None and not note["stocks"]
    assert all(o["signal"] == DAYS[-1] for o in note["pending"])


def test_wrong_calendar_or_unregistered_setup_cannot_start():
    cfg = study.audit.study.ledger.Setup("unregistered", 60, 0, False, False)
    _, batch = _book()
    with pytest.raises(ValueError, match="unregistered"):
        study.Book(cfg, batch.funds, observations=defaultdict(dict))
    with pytest.raises(ValueError, match="snapshot"):
        study.replay(None, None)


def test_bounded_receipt_is_reused_and_never_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(study.audit, "FOLDER", tmp_path)
    stamp = "20261229-1610"
    sample = {"contract": study.contract(), "test": "合成"}
    key = study.store(stamp, sample)
    assert study.store(stamp, sample) == key
    with pytest.raises(ValueError, match="different"):
        study.store(stamp, dict(sample, test="other"))
    assert study.read(stamp, key) == sample
    with pytest.raises(ValueError, match="digest"):
        study.read(stamp, "0" * 64)
    with pytest.raises(ValueError, match="stamp"):
        study.store("../invalid", sample)
    assert len(list(tmp_path.iterdir())) == 1
