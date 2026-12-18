"""Read-only backtest overfitting diagnostics. Never changes factor gates.

Implements the CSCV (Combinatorially-Symmetric Cross-Validation) probability of
backtest overfitting (PBO) from Bailey / Borwein / Lopez de Prado / Zhu (2017),
and a block-bootstrap significance test for a single challenger-vs-incumbent
comparison.  Both operate on daily RankIC1 (or any aligned return) series and
only report a confidence evidence -- they never write ``factor_profile``, never
flip a factor direction, and never feed a factor gate.

All arithmetic uses ``Decimal`` with precision 28, reusing the shared
``app.factors.rank_ic`` mean / standard deviation helpers, so results are
exactly reproducible for a fixed ``seed``.
"""

from __future__ import annotations

import random
from decimal import Decimal
from itertools import combinations

from app.factors.rank_ic import mean, standard_deviation

METHOD = "backtest_overfit_v1"

# Fixed authoring constants, not estimated and not tuned against test data.
DEFAULT_S_BLOCKS = 16
MAX_ENUMERATE_COMBOS = 20_000
BOOTSTRAP_REPLICATES = 10_000
BOOTSTRAP_BLOCK_LEN = 10
MISSING_ALIGNMENT_LIMIT = Decimal("0.20")
SIGNIFICANCE_LEVEL = Decimal("0.05")

# Work in signed fixed-point integers during resampling, then divide back.
_RESCALE = 100_000_000


def _sharpe(series: list[Decimal]) -> Decimal | None:
    """Mean / standard deviation of a non-empty, non-constant series."""
    avg = mean(series)
    sd = standard_deviation(series)
    if avg is None or sd is None or sd == 0:
        return None
    return avg / sd


def _relative_rank(test_sharpes: list[Decimal | None], best_col: int) -> Decimal | None:
    """Rank of the best column within the test-set sharpe vector, in [0, 1].

    Lower is better; a rank of 1 means the best column is worst on the test set.
    None sharpe values (constant columns) sort worst.
    """
    if best_col < 0 or best_col >= len(test_sharpes):
        return None
    ordered = sorted(
        range(len(test_sharpes)),
        key=lambda i: (test_sharpes[i] is None, -(test_sharpes[i] or Decimal(0))),
    )
    position = ordered.index(best_col)
    return Decimal(position) / Decimal(len(test_sharpes) - 1)


def cscv_pbo(
    columns: list[list[Decimal | None]],
    *,
    s_blocks: int = DEFAULT_S_BLOCKS,
    seed: int = 0,
) -> dict:
    """Probability of backtest overfitting over a matrix of aligned columns.

    ``columns`` is ``M`` where each inner list is one strategy/config's aligned
    daily series (RankIC1 or return).  Columns must share a common length ``T``.
    ``s_blocks`` must be an even divisor count of ``T``.

    Returns a report dict; on unusable input returns ``status != "ok"``.
    """
    if s_blocks < 2 or s_blocks % 2 != 0:
        raise ValueError("s_blocks must be an even integer >= 2")
    if not columns:
        return {"status": "no_columns", "method": METHOD}
    n_cols = len(columns)
    t_len = {len(col) for col in columns}
    if len(t_len) != 1:
        return {"status": "unaligned_columns", "method": METHOD, "lengths": sorted(t_len)}
    t_len = t_len.pop()
    if t_len < s_blocks:
        return {
            "status": "insufficient_series",
            "method": METHOD,
            "series_length": t_len,
            "s_blocks": s_blocks,
        }

    # Align on the common calendar: a column may carry None on some days.
    # Require the worst column's missing share to stay within the limit.
    max_missing = max(
        sum(v is None for v in col) / Decimal(len(col)) for col in columns
    )
    if max_missing > MISSING_ALIGNMENT_LIMIT:
        return {
            "status": "insufficient_alignment",
            "method": METHOD,
            "max_missing_share": str(max_missing),
            "limit": str(MISSING_ALIGNMENT_LIMIT),
        }

    block_len = t_len // s_blocks
    # Per column, slice into per-block lists so any train/test partition can be
    # concatenated cheaply.
    col_blocks = [
        [col[i * block_len : (i + 1) * block_len] for i in range(s_blocks)]
        for col in columns
    ]

    total_combos = _n_choose_k(s_blocks, s_blocks // 2)
    sampled = total_combos > MAX_ENUMERATE_COMBOS
    rng = random.Random(seed)
    if sampled:
        combos = [
            tuple(sorted(rng.sample(range(s_blocks), s_blocks // 2)))
            for _ in range(MAX_ENUMERATE_COMBOS)
        ]
        combos = list(dict.fromkeys(combos))
    else:
        combos = list(combinations(range(s_blocks), s_blocks // 2))

    overfit_count = 0
    best_col_ranks: list[Decimal] = []
    for train_idx in combos:
        test_idx = [i for i in range(s_blocks) if i not in train_idx]
        train_sharpes: list[Decimal | None] = []
        test_sharpes: list[Decimal | None] = []
        for col in col_blocks:
            train_series = [v for i in train_idx for v in col[i] if v is not None]
            test_series = [v for i in test_idx for v in col[i] if v is not None]
            train_sharpes.append(_sharpe(train_series))
            test_sharpes.append(_sharpe(test_series))
        if all(s is None for s in train_sharpes):
            continue
        best = max(
            range(n_cols),
            key=lambda i: (train_sharpes[i] is None, train_sharpes[i] or Decimal("-inf")),
        )
        rank = _relative_rank(test_sharpes, best)
        if rank is None:
            continue
        best_col_ranks.append(rank)
        if rank >= Decimal("0.5"):
            overfit_count += 1

    if not best_col_ranks:
        return {"status": "no_valid_combinations", "method": METHOD}

    pbo = Decimal(overfit_count) / Decimal(len(best_col_ranks))
    return {
        "status": "ok",
        "method": METHOD,
        "pbo": str(pbo),
        "s_blocks": s_blocks,
        "n_columns": n_cols,
        "series_length": t_len,
        "block_len": block_len,
        "combinations_evaluated": len(best_col_ranks),
        "combinations_total": total_combos,
        "sampled": sampled,
        "seed": seed,
        "rank_mean": str(mean(best_col_ranks)),
        "rank_sd": str(standard_deviation(best_col_ranks)),
    }


def _n_choose_k(n: int, k: int) -> int:
    from math import comb

    return comb(n, k)


def block_bootstrap_difference(
    a: list[Decimal | None],
    b: list[Decimal | None],
    *,
    block_len: int = BOOTSTRAP_BLOCK_LEN,
    replicates: int = BOOTSTRAP_REPLICATES,
    seed: int = 0,
) -> dict:
    """Significance of ``a`` vs ``b`` via block bootstrap of the difference.

    Uses a moving-block bootstrap (block length ``block_len``) to preserve the
    series' temporal dependence, then tests whether the mean difference is
    positive.  Returns ``p_value`` and a ``significant`` flag at 5%.
    """
    if block_len < 1 or replicates < 1:
        raise ValueError("block_len >= 1 and replicates >= 1 required")
    pairs = [(x, y) for x, y in zip(a, b, strict=True) if x is not None and y is not None]
    if len(pairs) < 2:
        return {"status": "insufficient_pairs", "method": METHOD}

    diffs = [x - y for x, y in pairs]
    # Scale to signed ints for reproducible resampling.
    scaled = [int((d * _RESCALE).to_integral_value()) for d in diffs]
    n = len(scaled)
    if n <= block_len:
        blocks = [scaled]
    else:
        blocks = [scaled[i : i + block_len] for i in range(n - block_len + 1)]

    observed = mean(diffs)
    rng = random.Random(seed)
    means: list[Decimal] = []
    for _ in range(replicates):
        draw = [rng.choice(blocks) for _ in range((n + block_len - 1) // block_len)]
        flat = [v for block in draw for v in block][:n]
        means.append(Decimal(sum(flat)) / Decimal(_RESCALE) / Decimal(n))

    p_value = Decimal(sum(1 for m in means if m <= 0)) / Decimal(replicates)
    return {
        "status": "ok",
        "method": METHOD,
        "block_len": block_len,
        "replicates": replicates,
        "seed": seed,
        "n_observations": n,
        "observed_mean_diff": str(observed),
        "p_value": str(p_value),
        "significant": p_value < SIGNIFICANCE_LEVEL,
        "significance_level": str(SIGNIFICANCE_LEVEL),
    }
