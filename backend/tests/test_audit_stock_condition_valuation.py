import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256

import duckdb
import pytest

from scripts.research.audit_stock_common_equity_limits import _limit, energy_eps, rail_eps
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


def test_energy_common_profit_handles_eps_precision_and_other_equity():
    prior = {"shares": "4757389916", "treasury": "0", "basic_eps": "0.3555",
             "parent_profit": "1964477405.04", "parent_recurring": "1799952781.71"}
    annual = {"weighted_shares": "4757389916", "ordinary_profit": "1480300376.89",
              "ordinary_recurring": "1249670885.97"}
    current = {"shares": "4757389916", "treasury": "0", "basic_eps": "0.40",
               "parent_profit": "2210230812.81", "parent_recurring": "2150099223.92",
               "parent_equity": "52366143198.80", "other_equity": "18798811320.76"}
    result = energy_eps(prior, annual, current)
    lower, upper = result["eps"]
    assert upper - lower == D("0.01010")
    assert result["equity"] == D("33567331878.04")
    ordinary = _limit("000027.SZ", D("6.38"), D("6.23"), lower, D("10.58"))
    recurring = _limit("000027.SZ", D("6.38"), D("6.23"), result["recurring_eps"][0], D("10.58"))
    assert (ordinary["limit"], ordinary["first_day"]) == (D("5.25"), 2)
    assert (recurring["limit"], recurring["first_day"]) == (D("4.86"), 3)
    with pytest.raises(ValueError, match="share base"):
        energy_eps(prior, annual, {**current, "shares": "4757389917"})


def test_rail_buyback_uses_both_share_classes_and_only_incremental_principal():
    prior = {"parent_profit": "1456266050", "parent_recurring": "1103490432"}
    annual = {"parent_profit": "1425789018", "parent_recurring": "1062284265"}
    current = {"parent_profit": "1359060714", "parent_recurring": "1364880358",
               "prior_cmp_parent_profit": prior["parent_profit"],
               "prior_cmp_parent_recurring": prior["parent_recurring"],
               "parent_equity": "29109563723", "shares": "7083537000",
               "treasury_cost": "59999817"}
    interim = {"repurchased_as_of_period": "20012300", "repurchase_paid_pre_fee": "59995617"}
    final = {"repurchased": "32653700", "repurchase_paid_pre_fee": "99999171",
             "before_total": "7083537000", "after_total": "7050883300",
             "after_a": "5619583300", "after_h": "1431300000"}
    result = rail_eps(prior, annual, current, interim, final)
    assert result["equity"] == D("29069560169")
    assert result["shares"] == D("7050883300")
    assert _limit("601333.SH", D("3.20"), D("3.16"), result["eps"][0], D("6.18"))["limit"] == D(
        "2.82",
    )
    with pytest.raises(ValueError, match="both ordinary share classes"):
        rail_eps(prior, annual, current, interim, {**final, "after_h": "0"})
