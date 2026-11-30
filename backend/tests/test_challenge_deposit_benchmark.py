from datetime import date
from decimal import Decimal

from scripts.research.challenge_deposit_benchmark import (
    Quote,
    RateTable,
    load_rates,
    maturity,
    redeemable_curve,
)


def test_rates_use_verified_table_date_and_regular_fixed_deposit_rows():
    rates = load_rates()

    assert len(rates.quotes) == 14
    assert rates.as_of(date(2013, 4, 12)).one_year_pct == Decimal("3.25")
    assert rates.as_of(date(2025, 5, 20)).one_year_pct == Decimal("1.10")
    assert rates.as_of(date(2025, 5, 21)).one_year_pct == Decimal("0.95")


def test_early_exit_uses_withdrawal_rate_and_renewal_preserves_earned_interest():
    rates = RateTable([
        Quote(date(2023, 12, 1), Decimal("0.35"), Decimal("2.85"), Decimal("3.25")),
        Quote(date(2024, 2, 1), Decimal("0.05"), Decimal("0.65"), Decimal("0.95")),
    ])
    observed = [date.fromisoformat(day) for day in (
        "2024-01-01", "2024-01-02", "2025-01-01", "2025-01-02", "2026-01-02",
    )]

    assert redeemable_curve(observed, rates, 12) == [Decimal(amount) for amount in (
        "100000", "100000", "100050.69", "103250", "104230.88",
    )]
    assert redeemable_curve(observed, rates, 12, include_early_interest=False) == [
        Decimal(amount) for amount in ("100000", "100000", "100000", "103250", "104230.88")
    ]


def test_three_month_term_renews_on_civil_maturity_even_between_observations():
    rates = RateTable([
        Quote(date(2023, 10, 1), Decimal("0"), Decimal("0.80"), Decimal("1.10")),
    ])
    observed = [date(2023, 11, 29), date(2023, 11, 30), date(2024, 5, 29)]

    assert maturity(date(2023, 11, 30), 3) == date(2024, 2, 29)
    assert redeemable_curve(observed, rates, 3)[-1] == Decimal("100400.40")
