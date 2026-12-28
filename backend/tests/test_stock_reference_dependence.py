from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as NS

import duckdb
import pytest

from scripts.research.audit_stock_reference_dependence import masking_report
from scripts.research.stock_status_audit import StatusAudit

SYMBOL = "600519.SH"
DAYS = [date(2026, 1, i) for i in (5, 6, 7, 8)]


def sample():
    quotes = {
        (SYMBOL, day): NS(
            symbol=SYMBOL, trade_date=day, open=D(10), close=D(10), volume=100, amount=1000,
            limit_up=D(11), limit_down=D(9), pre_close=D(30), security_type="stock",
            quality_status="trusted", is_suspect=False, is_suspended=False,
            source_name="test", special_treatment_status="normal",
        ) for day in DAYS
    }
    # An original pair that admits the fill but conflicts with adjacent-close inference.
    last = quotes[SYMBOL, DAYS[-1]]
    last.limit_up = D("11.01")
    last.open = D("10.999")
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE TABLE control.market.security_status_event AS
            SELECT ? symbol, unnest(?) trade_date, 'normal' status, 'vendor' source_name, 1 batch_id
        """, [SYMBOL, DAYS])
        audit = StatusAudit(con, {SYMBOL: DAYS}, {}, D(2), stored_quotes=quotes)
    # Simulate subsequent bar enrichment. Only audit.bands contains the frozen truth.
    last.limit_up = D(11)
    return NS(quotes=quotes, audit=audit, events={})


def test_hide_all_three_fields_before_scoring_both_sides_with_slippage():
    inputs = sample()
    before = deepcopy((inputs.quotes, inputs.audit.bands, inputs.audit.evidence))
    fill = NS(symbol=SYMBOL, trade_date=DAYS[-1], side="buy", fill_price=D("11.0012"))
    report = masking_report(inputs, DAYS, [fill])
    assert report["stored_pairs"] == 4
    assert report["groups"]["filled"] == {"different": 1, "buy_changed": 1, "fill_rejected": 1}
    assert report["groups"]["all"] == {
        "matched": 2, "different": 1, "unavailable": 1, "fill_rejected": 1,
        "buy_changed": 2, "sell_changed": 1,
    }
    assert (inputs.quotes, inputs.audit.bands, inputs.audit.evidence) == before
    assert masking_report(inputs, DAYS, [fill]) == report


def test_preserve_ex_date_and_never_bridge_a_missing_or_suspended_session():
    inputs = sample()
    inputs.events[DAYS[1]] = {
        SYMBOL: NS(kind="cash_dividend", cash_per_share=D(1), extra_shares=D(0)),
    }
    inputs.quotes[SYMBOL, DAYS[1]].is_suspended = True
    report = masking_report(inputs, DAYS, [])
    assert report["groups"]["ex_date"]["different"] == 1
    assert report["groups"]["ordinary"]["unavailable"] == 2
    assert report["first_exceptions"][1][3:6] == ("inferred_ex_date", D("9.90"), D("8.10"))


def test_half_cent_rounding_difference_is_one_disagreement_with_two_features():
    inputs = sample()
    inputs.quotes[SYMBOL, DAYS[0]].close = D("10.05")
    inputs.audit.bands[SYMBOL, DAYS[1]] = ("stored_unverified", D("11.06"), D("9.04"))
    inputs.audit.bands[SYMBOL, DAYS[-1]] = ("stored_unverified", D(11), D(9))
    report = masking_report(inputs, DAYS, [])
    assert report["groups"]["all"]["different"] == 1
    assert report["difference_features"] == {
        "ordinary:symmetric_unadjusted": 1, "ordinary:lower_one_cent_below": 1,
    }


def test_refuse_non_original_policy_or_ambiguous_fills():
    inputs = sample()
    trade = NS(symbol=SYMBOL, trade_date=DAYS[2])
    with pytest.raises(ValueError, match="duplicate"):
        masking_report(inputs, DAYS, [trade, trade])
    inputs.audit.adjacent_keys = frozenset({(SYMBOL, DAYS[1])})
    with pytest.raises(ValueError, match="original"):
        masking_report(inputs, DAYS, [])
