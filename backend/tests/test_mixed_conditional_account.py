"""Daily adverse selection, auction conflicts and action settlement on synthetic exchanges."""

from decimal import Decimal as D

import pytest

from scripts.research import mixed_conditional_account as c
from tests.test_mixed_cash_account import DAYS, PICKS, F, S, environment
from tests.test_replay_mixed_sources import candidates


def session(*, dividend=False, **kwargs):
    m = environment(**kwargs)
    if not dividend:
        m.inputs.events.clear()
    for bar in (*m.inputs.quotes.values(), *m.funds.bars.values()):
        bar.low = bar.close
    return m


def bar(m, i, close, *, opening=None, low=None, band=(9, 11), s=S):
    k = s, DAYS[i]
    q = (m.inputs.quotes if s == S else m.funds.bars)[k]
    q.open = D(opening or close)
    q.close = D(close)
    q.low = D(low or min(q.open, q.close))
    q.high = max(q.close, q.open)
    if s == S:
        m.policy.bands[k] = ("test", D(band[1]), D(band[0]))
    else:
        m.limits[k] = D(band[1]), D(band[0])
    return q


def launch(
    m, name="core_limit", n=8, *, picks=PICKS[:1], interval=20, stress=False, supplemental=False,
    book=c.Book, choices=None,
):
    b = book(c.sources.ledger.Setup(name, interval, 0, supplemental, stress), m.funds, trace=True)
    for i, d in enumerate(DAYS[:n]):
        basket = picks if choices is None else choices(i)
        b.step(m.day(d), {name: c.sources.Choices(tuple(basket))})
    return b, b.outcome(DAYS[:n])


def test_exact_tick_and_identical_control_rankings():
    picks = c.queues(*candidates())
    assert tuple(picks) == c.NAMES
    assert picks["old"] is picks["old_limit"] is picks["old_next"]
    assert picks["core"] is picks["core_limit"] is picks["core_next"]
    assert c.threshold(S, D("10.01")) == D("9.20")
    assert c.threshold(F, D("1.009")) == D(".928")
    with pytest.raises(ValueError, match="anchor"):
        c.threshold(S, D("10.011"))
    with pytest.raises(ValueError, match="unexpected"):
        launch(session(), name="other")


@pytest.mark.parametrize("base", ["old", "core"])
@pytest.mark.parametrize("stress", [True, False])
@pytest.mark.parametrize("supplemental", [True, False])
def test_controls_match_source_including_traces_and_no_touch_accounts(base, stress, supplemental):
    args = dict(picks=PICKS, stress=stress, supplemental=supplemental)
    m = session(dividend=True)
    original = launch(m, base, 24, book=c.sources.Book, **args)[1]
    assert original == launch(m, base, 24, **args)[1]
    for mode in ("limit", "next"):
        result = launch(m, base+"_"+mode, 24, **args)[1]
        stats = result.pop("condition")
        assert stats["possible"] == 0 and stats["armed"] == stats["not_reached"]
        assert {**result, "name": base} == original


@pytest.mark.parametrize("stress", [True, False])
def test_entry_day_low_not_sellable_touch_equals_limit_cannot_prove_rebound_then_gap(stress):
    m = session()
    bar(m, 1, "10.2", opening="10.01", low="9")
    q = bar(m, 2, "9.20", low="9.20")
    q.high = D(11)  # Unknown if this preceded the low.
    bar(m, 3, "9.21", opening="9.02")
    book, row = launch(m, stress=stress)
    stats = row["condition"]
    assert stats["possible"] == stats["attempts"] == 2
    assert stats["gap"] == stats["filled"] == stats["rejected"] == stats["missed"] == 1
    assert stats["reasons"] == {"no_rebound": 1}
    entry, exit_ = book.fills
    assert exit_[:6] == (DAYS[2], DAYS[3], S, -entry[3], D("9.20"), D("9.20"))
    assert exit_[9] == "condition_limit" and row["fees"]["commission"] == 10
    assert row["final"] == 50000 + (exit_[5]-entry[5])*entry[3] - row["friction"]
    assert row == book.outcome(DAYS[:8])


def test_next_pending_end_gap_down_and_exactly_one_repriced_retry():
    m = session()
    bar(m, 2, "9.10")
    bar(m, 3, "8.50", opening="8.19", band=("8.19", "10.01"))
    bar(m, 4, "7.90", opening="7.66", band=("7.65", "9.35"))
    first, x = launch(m, "old_next", 3)
    second, y = launch(m, "old_next", 4)
    final, z = launch(m, "old_next", 5)
    assert x["condition"]["pending"] == y["condition"]["pending"] == 1
    assert x["condition"]["attempts"] == y["condition"]["retry"] == 0
    assert first.pending[0].limit == D("8.19") and not first.pending[0].second
    assert second.pending[0].limit == D("7.65") and second.pending[0].second
    assert first.pending[0].quantity == second.pending[0].quantity == -first.holdings[S]
    assert final.fills[-1][5] == D("7.66") and final.fills[-1][-1]
    stats = z["condition"]
    assert stats["attempts"] == stats["overlap"] == 2
    assert stats["retry"] == stats["rejected"] == stats["possible"] == 1
    assert stats["filled"] == stats["below"] == 1 and not stats["missed"]
    assert not z["pending"] and z["audit"]["reject_limit_down"] == 1


def test_second_failure_does_not_send_a_third_sale_or_double_count_its_touch():
    m = session()
    bar(m, 2, 10, low="9.20")
    for i in (3, 4):
        bar(m, i, 10, opening=9)
    book, row = launch(m, "core_next")
    stats = row["condition"]
    assert stats["pending"] == stats["filled"] == 0
    assert stats["attempts"] == stats["rejected"] == 2
    assert stats["possible"] == stats["missed"] == stats["retry"] == 1
    assert stats["reasons"] == {"limit_down": 1}
    assert book.holdings == {S: book.fills[0][3]} and len(book.log) == 3


@pytest.mark.parametrize("bad", ["unknown", "missing", "low", "bad_high", "outside"])
def test_unknown_status_missing_band_or_inconsistent_price_proves_nothing(bad):
    m = session()
    k = S, DAYS[2]
    q = bar(m, 2, 10, low=9)
    if bad == "unknown":
        m.policy.status[k] = "uncertain"
    elif bad == "missing":
        del m.policy.bands[k]
    elif bad == "low":
        q.low = None
    elif bad == "bad_high":
        q.high = D("9.99")
    else:
        q.low = D("8.99")
    row = launch(m)[1]
    assert row["trades"] == row["condition"]["unknown"] == 1
    assert row["condition"]["possible"] == 0


def test_at_daily_floor_is_not_a_fill_even_with_a_higher_close():
    m = session()
    bar(m, 2, "9.5", low="9.20", band=("9.20", "11.20"))
    stats = launch(m)[1]["condition"]
    assert stats["reasons"] == {"outside_or_at_floor": 1}
    assert stats["possible"] == stats["missed"] == 1 and not stats["attempts"]


@pytest.mark.parametrize("mode", ["next", "limit"])
def test_regular_rebalance_cannot_immediately_buy_back_a_triggered_exit(mode):
    m = session()
    bar(m, 20, 10, low=9)
    for i in (21, 22):
        bar(m, i, 10, opening=9 if i == 21 else "9.10")
    book, row = launch(m, "core_"+mode, 24)
    assert row["trades"] == row["audit"]["decisions"] == 2
    assert row["condition"]["filled"] == 1 and not book.holdings
    assert not row["pending"] and book.fills[1][1] == DAYS[22 if mode == "next" else 20]


def test_limit_wait_cannot_add_on_a_drop_but_can_reduce_at_a_regular_review():
    m = session()
    bar(m, 20, 9)
    bar(m, 21, "9.80", band=("8.10", "9.90"))
    # At 9, a full seat would allow adding shares. A triggered exit cannot add or retry a buy.
    book, row = launch(m, n=24)
    assert row["trades"] == 1 and book.holdings[S] == 500
    assert row["condition"]["reasons"] == {"no_rebound": 1}
    book, row = launch(m, n=24, choices=lambda i: PICKS[:1] if i < 20 else ())
    assert row["trades"] == 2 and not book.holdings
    assert row["condition"]["filled"] == 0 and book.fills[1][1] == DAYS[21]


def test_opening_order_lock_addition_keeps_anchor_and_full_exit_resets_it():
    m = session()
    bar(m, 20, "9.25")
    bar(m, 21, "9.20", opening="9.05", low=9)
    bar(m, 22, "9.50", low="9.20")
    book, result = launch(m, n=24)
    notes = book.fills
    assert [r[3] for r in notes] == [500, 100, -600]
    assert notes[-1][5] == D("9.20") and result["condition"]["overlap"] == 1
    # A separate, closed spell uses the later entry, even on an otherwise similar path.
    bar(m, 2, 10, low=9)
    bar(m, 21, "9.20", opening="9.05", low=9)
    bar(m, 22, 9, low="8.32", band=("8.28", "10.12"))
    book, result = launch(m, n=24)
    assert result["condition"]["new"] == result["condition"]["filled"] == 2
    assert book.fills[-1][5] == D("8.32")


def test_new_sale_after_ex_date_rejects_stale_next_order_and_pays_fifo_tax():
    m = session(dividend=True)
    bar(m, 3, 10, low=9)
    bar(m, 4, "9.50", low=9)
    bar(m, 5, "9.10", low="8.74", band=("8.55", "10.45"))
    bar(m, 6, "9.05", band=("8.19", "10.01"))
    book, row = launch(m, "old_next")
    stats = row["condition"]
    assert stats["action"] == stats["filled"] == stats["missed"] == 1
    assert stats["reasons"] == {"action_or_halt": 1} and not stats["retry"]
    assert book.fills[-1][1] == DAYS[6] and row["tax"] == 10 and row["stock_gross"] == 50
    assert row["final"] == 50040 - D(".95")*500 - row["friction"]


def test_ex_date_reanchors_at_close_and_a_fund_split_never_sells_at_the_old_price():
    m = session(convert=True, ex=3, dividend=True)
    bar(m, 4, "9.50", low=9)
    bar(m, 5, "9.10", low="8.74", band=("8.55", "10.45"))
    bar(m, 5, ".48", low=".460", s=F, band=(".45", ".55"))
    book, row = launch(m, picks=PICKS)
    assert row["condition"]["action"] == row["condition"]["filled"] == 2
    assert row["tax"] == 10 and row["splits"] == 1
    exits = {s: (d, n, px) for _, d, s, n, _, px, *_ in book.fills if n < 0}
    assert exits == {
        S: (DAYS[5], -500, D("8.74")), F: (DAYS[5], -2*book.fills[1][3], D(".460")),
    }


def halt(m, day):
    m.confirmed_halts = m.inputs.suspended_days = frozenset({(S, day)})
    del m.inputs.quotes[S, day]


def test_pure_halt_keeps_original_anchor_and_blocks_rejected_opening_retries():
    m = session()
    bar(m, 2, "9.60")
    halt(m, DAYS[3])
    bar(m, 4, "9.30", low="9.20")
    book, row = launch(m)
    assert book.fills[-1][5] == D("9.20") and row["condition"]["suspended"] == 1
    bar(m, 2, 10, low=9)
    bar(m, 4, "9.30")
    book, row = launch(m, "old_next")
    assert row["condition"]["missed"] == 1 and row["condition"]["retry"] == 0
    assert book.holdings[S] == 500 and not book.pending


def test_action_on_a_halt_rearms_after_first_valid_close_even_without_a_release_veto():
    m = session(dividend=True)
    halt(m, DAYS[4])
    bar(m, 5, "9.50", low=9)
    # Isolate an alternate release protocol in which the halt is lifted without a new veto.
    # The actual deferred stock tax ledger also vetoes the first quoted release session.
    book, _ = launch(m, n=4)
    book._after_open(m.day(DAYS[4]), {S}, {}, {}, {}, len(book.fills))
    assert book._watch[S] == (500, None)
    book._after_open(m.day(DAYS[5]), set(), {}, {}, {}, len(book.fills))
    assert book._watch[S] == (500, D("8.74")) and len(book.fills) == 1


def test_incomplete_accounts_do_not_contribute_partial_exit_statistics():
    _, row = launch(session(terminate=True))
    assert row["completed_closes"] == 6
    assert "blocked" in row and "condition" not in row and "total" not in row


def test_two_independent_retries_share_one_cash_and_quantity_budget():
    m = session(ex=3)
    bar(m, 20, 10, low=9)
    bar(m, 21, 10, opening=9)
    bar(m, 21, 1, opening=".90", s=F, band=(".90", "1.10"))

    def choices(i):
        return PICKS if i < 20 else ()

    waiting, _ = launch(m, "core_next", 22, choices=choices)
    assert len(waiting.pending) == 2 and all(o.second for o in waiting.pending)
    assert {o.symbol: -o.quantity for o in waiting.pending} == waiting.holdings
    assert sum(o.reserve for o in waiting.pending) <= waiting.cash
    book, row = launch(m, "core_next", 24, choices=choices)
    assert not book.holdings and row["trades"] == 4
    assert row["condition"]["retry"] == row["condition"]["filled"] == 1
    assert row["audit"]["reject_limit_down"] == 2
    assert [r[2] for r in book.fills[-2:]] == [S, F]


def test_small_odd_lot_cannot_use_expected_proceeds_to_fund_a_fee():
    m = session()
    bar(m, 2, 1, low=".910", s=F, band=(".90", "1.10"))
    # Isolate a one-unit residual position and no unreserved cash.
    for name in ("core_limit", "core_next"):
        book = c.Book(c.sources.ledger.Setup(name, 20, 0, False, False), m.funds)
        book.holdings[F] = 1
        book.prices[F] = D(1)
        book._free = D()
        market = m.day(DAYS[2])
        book._touched = {}
        book._observe(market, F, 1, D(".920"), {}, {})
        if name.endswith("next"):
            assert book._submit(market, D(1), D(), book._touched, False) == ((), D())
        assert book._counts["missed"] == 1 and not book._counts["attempts"]
        assert not book.fills and not book.pending


def test_bounded_receipts_and_a_changed_low_can_change_only_the_evidence():
    m = session()
    for i in range(2, 8):
        bar(m, i, "9.20", low="9.19")
    book, row = launch(m)
    stats = row["condition"]
    assert len(stats["examples"]) == 4 and stats["missed"] == 6
    bar(m, 7, "9.20", low="9.18")
    other = launch(m)[1]
    assert stats["sha256"] != other["condition"]["sha256"]
    for key in ("orders_sha256", "fills_sha256", "equity_sha256"):
        assert row[key] == other[key]
    book._counts["missed"] -= 1
    with pytest.raises(ValueError, match="do not reconcile"):
        book.outcome(DAYS[:8])
