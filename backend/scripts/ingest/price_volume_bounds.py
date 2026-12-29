"""Integer feasibility of a reported price range, traded shares and turnover."""


def feasible_prints(
    open_fen: int, high_fen: int, low_fen: int, close_fen: int, shares: int, amount_fen: int,
) -> bool:
    """Can whole shares at positive whole-fen prices produce these six fields?

    This checks arithmetic consistency only. No inference about trade order
    beyond the first and last prices, participant identity or available fills.
    """
    values = (open_fen, high_fen, low_fen, close_fen, shares, amount_fen)
    if any(type(value) is not int or value <= 0 for value in values):
        return False
    if not low_fen <= open_fen <= high_fen or not low_fen <= close_fen <= high_fen:
        return False
    if low_fen == high_fen:
        return amount_fen == shares * low_fen

    # A non-flat interval needs distinct first and last prints even when their
    # prices match. Reserve an extra share at each extreme not yet represented.
    required = [open_fen, close_fen]
    for price in (low_fen, high_fen):
        if price not in required:
            required.append(price)
    remaining = shares - len(required)
    remainder = amount_fen - sum(required)
    return remaining >= 0 and low_fen * remaining <= remainder <= high_fen * remaining
