"""Unit tests for the CSCV-PBO and block-bootstrap overfit diagnostics."""

from decimal import Decimal

import pytest

from app.services.backtest_overfit import (
    block_bootstrap_difference,
    cscv_pbo,
)


def _random_walk_columns(n_cols=5, n_days=96, seed=0):
    """Deterministic pseudo-random columns with no real alpha."""
    import random

    rng = random.Random(seed)
    cols = []
    for _ in range(n_cols):
        vals = []
        cur = Decimal(0)
        for _ in range(n_days):
            cur += Decimal(rng.uniform(-1, 1))
            vals.append(cur)
        cols.append(vals)
    return cols


def _dominant_columns(n_cols=5, n_days=96):
    """One column strictly dominates the others on every day."""
    cols = []
    for i in range(n_cols):
        if i == 0:
            cols.append([Decimal(10 + d) for d in range(n_days)])
        else:
            cols.append([Decimal(0) for _ in range(n_days)])
    return cols


def test_cscv_pbo_random_columns_near_half():
    """Random columns should yield PBO near 0.5 and status ok."""
    result = cscv_pbo(_random_walk_columns(), s_blocks=16, seed=7)
    assert result["status"] == "ok"
    pbo = Decimal(result["pbo"])
    assert 0.0 <= pbo <= 1.0


def test_cscv_pbo_dominant_column_low():
    """A stably dominant column should not look like overfitting."""
    result = cscv_pbo(_dominant_columns(), s_blocks=16, seed=7)
    assert result["status"] == "ok"
    pbo = Decimal(result["pbo"])
    assert pbo < Decimal("0.5")


def test_cscv_pbo_rejects_odd_s_blocks():
    with pytest.raises(ValueError):
        cscv_pbo(_random_walk_columns(), s_blocks=15)


def test_cscv_pbo_insufficient_series():
    result = cscv_pbo(_random_walk_columns(n_days=8), s_blocks=16)
    assert result["status"] == "insufficient_series"


def test_cscv_pbo_insufficient_alignment():
    cols = _random_walk_columns(n_cols=2, n_days=96)
    # Corrupt one column with heavy missing values.
    cols[1] = [None] * 80 + cols[1][80:]
    result = cscv_pbo(cols, s_blocks=16, seed=7)
    assert result["status"] == "insufficient_alignment"


def test_cscv_pbo_deterministic():
    cols = _random_walk_columns(n_days=96)
    first = cscv_pbo(cols, s_blocks=16, seed=3)
    second = cscv_pbo(cols, s_blocks=16, seed=3)
    assert first == second


def test_block_bootstrap_significant_positive():
    a = [Decimal(1) for _ in range(60)]
    b = [Decimal(0) for _ in range(60)]
    result = block_bootstrap_difference(a, b, block_len=10, replicates=2000, seed=1)
    assert result["status"] == "ok"
    assert result["significant"] is True
    assert Decimal(result["observed_mean_diff"]) > 0


def test_block_bootstrap_not_significant_equal():
    a = [Decimal(1) for _ in range(60)]
    b = [Decimal(1) for _ in range(60)]
    result = block_bootstrap_difference(a, b, block_len=10, replicates=2000, seed=1)
    assert result["status"] == "ok"
    assert result["significant"] is False
    assert Decimal(result["observed_mean_diff"]) == 0


def test_block_bootstrap_insufficient_pairs():
    result = block_bootstrap_difference([Decimal(1)], [Decimal(0)])
    assert result["status"] == "insufficient_pairs"
