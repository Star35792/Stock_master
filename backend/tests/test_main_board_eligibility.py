from dataclasses import replace
from datetime import date

import duckdb
import pytest

from scripts.research import main_board_eligibility as elig

BEFORE = date(2021, 4, 2)
AFTER = date(2021, 4, 6)


def venue(symbol, **overrides):
    default = elig.Listing(
        symbol, symbol[:6], symbol.split(".")[-1], "stock", "CNY", date(2015, 1, 1), None,
    )
    return elig.Universe({symbol: replace(default, **overrides)}, "")


@pytest.mark.parametrize("symbol", ["002001.SZ", "002013.SZ", "003001.SZ", "004999.SZ"])
def test_merger_is_dated_and_delisted_raw_form_is_valid(symbol):
    pool = venue(symbol, raw=symbol, delisted=date(2023, 3, 17))
    assert not pool.can_add(symbol, BEFORE, "normal")
    assert pool.can_add(symbol, AFTER, "normal")
    assert not pool.can_add(symbol, date(2023, 3, 17), "normal")


@pytest.mark.parametrize(
    "symbol", ["600030.SH", "601000.SH", "603000.SH", "605000.SH", "000001.SZ", "001200.SZ"],
)
def test_admission_requires_identity_lifetime_and_exact_status(symbol):
    pool = venue(symbol, listed=BEFORE)
    assert pool.can_add(symbol, BEFORE, "normal")
    for state in ("unknown", "st", "star_st", "provisional_normal", "conflict", "suspended", None):
        assert not pool.can_add(symbol, AFTER, state)
    for changes in (
        dict(listed=None), dict(listed=AFTER), dict(venue="BJ"), dict(raw="999999"),
        dict(kind="etf"), dict(kind="index"), dict(currency="USD"),
    ):
        assert not venue(symbol, **changes).admits(symbol, BEFORE)
    assert not elig.Universe({}, "").admits(symbol, AFTER)


@pytest.mark.parametrize(
    "symbol", [
        "300001.SZ", "301001.SZ", "688001.SH", "689001.SH", "830001.BJ", "920001.BJ",
        "900900.SH", "200001.SZ", "510300.SH", "001001.SZ", "001199.SZ", "600001.sh", "A.SH",
    ],
)
def test_unsupported_board_or_format_is_rejected_even_if_catalog_says_stock(symbol):
    assert not venue(symbol).can_add(symbol, AFTER, "normal")


def test_census_counts_overlapping_reasons_only_once():
    s = "002001.SZ"
    counts = elig.census(venue(s), [(s, BEFORE), (s, AFTER)], {(s, BEFORE): "st"})
    assert counts["excluded"] == 2
    assert counts["overlapping_reasons"] == {"before_merger": 1, "non_normal": 2}
    assert counts["statuses"] == {"st": 1, "unknown": 1}


def test_identity_digest_includes_currency_and_venue_and_rejects_duplicates():
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE TABLE control.market.security AS
            SELECT '600001.SH' symbol, '600001' raw_symbol, 'SH' exchange,
                   'stock' security_type, 'CNY' currency, DATE '2000-01-01' list_date,
                   NULL::DATE delist_date;
        """)
        original = elig.catalog(con)
        con.execute("UPDATE control.market.security SET currency = 'USD'")
        assert elig.catalog(con).sha256 != original.sha256
        con.execute("UPDATE control.market.security SET currency = 'CNY', exchange = 'SZ'")
        assert elig.catalog(con).sha256 != original.sha256
        con.execute("INSERT INTO control.market.security FROM control.market.security")
        with pytest.raises(ValueError, match="ambiguous"):
            elig.catalog(con)


def test_both_exchange_calendars_must_cover_the_exact_dates():
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE TABLE control.market.trading_calendar AS
            SELECT 'SH' exchange, DATE '2021-04-06' trade_date, true is_open;
        """)
        with pytest.raises(ValueError, match="exchange"):
            elig.verify_days(con, [AFTER])
        con.execute("INSERT INTO control.market.trading_calendar VALUES ('SZ', ?, true)", [AFTER])
        elig.verify_days(con, [AFTER])
        with pytest.raises(ValueError, match="invalid"):
            elig.verify_days(con, [])
