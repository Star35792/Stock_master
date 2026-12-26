"""Shared cross-sectional IC mathematics.

Single source of truth for Pearson correlation, average-rank percentiles and
IC / RankIC used by both ``FactorCrossSectionService`` (factor profiles) and
``TrainingFactorSelector`` (per-window training selection).  All arithmetic
uses ``Decimal`` with precision 28 so that persisted values and artifact
snapshot hashes stay exactly reproducible; do not add a parallel float path.
"""

from decimal import Decimal, localcontext


def mean(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    return sum(values, Decimal()) / Decimal(len(values))


def standard_deviation(values: list[Decimal]) -> Decimal | None:
    avg = mean(values)
    if avg is None:
        return None
    variance = sum(((value - avg) ** 2 for value in values), Decimal()) / Decimal(len(values))
    with localcontext() as context:
        context.prec = 28
        return variance.sqrt()


def correlation(left: list[Decimal], right: list[Decimal]) -> Decimal | None:
    left_mean = mean(left)
    right_mean = mean(right)
    if left_mean is None or right_mean is None:
        return None
    # Keep the same accumulation order on each axis while centering each value only once.
    covariance = left_sum_squares = right_sum_squares = Decimal()
    for left_value, right_value in zip(left, right, strict=True):
        x = left_value - left_mean
        y = right_value - right_mean
        covariance += x * y
        # Keep the original Decimal power operation. Multiplication can round
        # the last digit differently at the precision boundary.
        left_sum_squares += x ** 2
        right_sum_squares += y ** 2
    if not left_sum_squares or not right_sum_squares:
        return None
    with localcontext() as context:
        context.prec = 28
        denominator = (left_sum_squares * right_sum_squares).sqrt()
        return covariance / denominator


def rank_values(values: dict[str, Decimal]) -> dict[str, Decimal]:
    """Average-rank percentiles in [0, 1]; ties share the average rank."""
    return _rank_sample(values, sorted(values))


def _rank_sample(values: dict[str, Decimal], symbols: list[str]) -> dict[str, Decimal]:
    # A stable value sort preserves the supplied alphabetical order within ties.
    ordered = sorted(symbols, key=values.__getitem__)
    count = len(ordered)
    if count == 0:
        return {}
    if count == 1:
        return {ordered[0]: Decimal("0.5")}
    denominator = Decimal(count - 1)
    ranks: dict[str, Decimal] = {}
    index = 0
    while index < count:
        symbol = ordered[index]
        end = index + 1
        value = values[symbol]
        while end < count and values[ordered[end]] == value:
            end += 1
        if end == index + 1:
            ranks[symbol] = Decimal(index) / denominator
        else:
            percentile = (Decimal(index + end - 1) / 2) / denominator
            for position in range(index, end):
                ranks[ordered[position]] = percentile
        index = end
    return ranks


def information_coefficient(
    factor_values: dict[str, Decimal],
    forward_returns: dict[str, Decimal],
) -> Decimal | None:
    common_symbols = sorted(factor_values.keys() & forward_returns.keys())
    if len(common_symbols) < 2:
        return None
    return correlation(
        [factor_values[symbol] for symbol in common_symbols],
        [forward_returns[symbol] for symbol in common_symbols],
    )


def rank_information_coefficient(
    factor_values: dict[str, Decimal],
    forward_returns: dict[str, Decimal],
) -> Decimal | None:
    common_symbols = sorted(factor_values.keys() & forward_returns.keys())
    if len(common_symbols) < 2:
        return None
    factor_ranks = _rank_sample(factor_values, common_symbols)
    return_ranks = _rank_sample(forward_returns, common_symbols)
    return correlation(
        [factor_ranks[symbol] for symbol in common_symbols],
        [return_ranks[symbol] for symbol in common_symbols],
    )
