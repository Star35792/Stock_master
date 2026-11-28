import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256

import duckdb
import pytest

from scripts.research.audit_stock_condition_valuation import (
    _file_metrics,
    _receipt,
    _valuation,
    earliest_band_touch,
)


def test_bank_net_profit_excludes_perpetual_distributions():
    report = {"manual_transcription": {
        "unit": "CNY_million", "reported_parent_net": "14741",
        "reported_parent_recurring_net": "14754", "perpetual_interest": "1430",
    }}
    assert _file_metrics(report, bank=True) == (D("13311000000"), D("13324000000"))


def test_price_caps_round_down_and_keep_the_conditions_separate():
    hb = _valuation(D("4.58"), D("1029654084.89"), D("37594693681.02"), D("7079387630"))
    bank = _valuation(D("6.82"), D("22529000000"), D("324603000000"), D("15914928468"))
    assert (hb["pe_15_cap"], hb["pb_1_5_cap"]) == (D("2.18"), D("7.96"))
    assert (bank["pe_15_cap"], bank["pb_1_5_cap"]) == (D("21.23"), D("30.59"))


@pytest.mark.parametrize("earnings", [D("0"), D("-47171489.00")])
def test_nonpositive_earnings_have_no_positive_pe_price_cap(earnings):
    result = _valuation(D("14.74"), earnings, D("2986073430.43"), D("300229482"))
    assert result["ttm_common_profit"] == earnings
    assert result["pe_15_cap"] is None
    assert result["pe_ttm"] is None
    assert result["pb_1_5_cap"] == D("14.91")


@pytest.mark.parametrize("late_field", ["observed", "finished"])
def test_receipt_requires_both_observation_and_finished_batch_before_cutoff(late_field):
    cutoff = datetime(2026, 11, 28, 3, 35, 20, tzinfo=UTC)
    early = cutoff - timedelta(seconds=1)
    payload = {"period_or_event": "2026-09-30", "symbol": "603898.SH"}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    observed = cutoff if late_field == "observed" else early
    finished = cutoff if late_field == "finished" else early
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE SCHEMA raw;
            CREATE TABLE raw.vendor_snapshot (
                id INT, batch_id INT, dataset VARCHAR, source_name VARCHAR,
                raw_payload JSON, row_hash VARCHAR
            );
            CREATE TABLE raw.import_batch (
                id INT, dataset VARCHAR, source_name VARCHAR, status VARCHAR,
                request_params JSON, finished_at TIMESTAMPTZ
            );
        """)
        db.execute(
            "INSERT INTO raw.vendor_snapshot VALUES (1, 2, 'filing', 'issuer_disclosure', ?, ?)",
            [encoded, sha256(encoded.encode()).hexdigest()],
        )
        db.execute(
            "INSERT INTO raw.import_batch VALUES "
            "(2, 'filing', 'issuer_disclosure', 'success', ?, ?)",
            [json.dumps({"observed_at_utc": observed.isoformat()}), finished],
        )
        scope = {"dataset": "filing", "source": "issuer_disclosure"}
        assert _receipt(db, 1, **scope, as_of=cutoff) is None
        assert _receipt(db, 1, **scope, as_of=cutoff + timedelta(seconds=1)) == (
            payload, observed, cutoff,
        )
        db.execute("UPDATE raw.vendor_snapshot SET raw_payload = '{}'")
        with pytest.raises(ValueError, match="payload changed"):
            _receipt(db, 1, **scope, as_of=cutoff + timedelta(seconds=1))


def test_lower_price_path_can_rule_out_touching_during_order_lifetime():
    first, floors = earliest_band_touch("000883.SZ", D("4.58"), D("2.18"))
    assert floors[:3] == [D("4.12"), D("3.71"), D("3.34")]
    assert first == 8
    assert earliest_band_touch("000883.SZ", D("4.58"), D("2.18"), through=3)[0] is None
    assert earliest_band_touch("600015.SH", D("6.82"), D("6.75"))[0] == 1


def test_lower_limit_rounds_the_exchange_price_and_enforces_a_tick():
    assert earliest_band_touch("603898.SH", D("15.25"), D("13.72"), through=1) == (
        None, [D("13.73")],
    )
    assert earliest_band_touch("603898.SH", D("0.03"), D("0.01"), through=3) == (
        2, [D("0.02"), D("0.01"), D("0.01")],
    )
