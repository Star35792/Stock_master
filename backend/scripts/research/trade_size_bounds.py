"""Can the known execution prices alone account for the reported turnover?

At the minimum possible execution count, every execution's price is known.
The first and last prices can coincide. Any remaining whole shares may enlarge
those executions, but cannot introduce an unobserved intermediate price.
"""

from math import gcd


def _floor_sum(count: int, divisor: int, slope: int, intercept: int) -> int:
    """Sum floor((slope*i + intercept) / divisor) for 0 <= i < count."""
    total = 0
    while count:
        # Remove whole linear terms first, including those of a decreasing line.
        whole, slope = divmod(slope, divisor)
        base, intercept = divmod(intercept, divisor)
        total += whole * count * (count - 1) // 2 + base * count
        # Count the remaining unit cells by rows, exchanging the axes. The
        # next divisor is strictly smaller, so volume is never a loop bound.
        count, intercept = divmod(slope * count + intercept, divisor)
        divisor, slope = slope, divisor
    return total


def _two_interiors(n: int, cost: int, high: int, u: int, v: int) -> bool:
    """After subtracting the low price, available prices are 0 < v < u < high."""
    # Allocate x shares at u and y at v. The remaining shares can be at the
    # two extremes iff both budgets are respected and cost-u*x-v*y is a
    # multiple of high. First keep just the x's for which an integer y exists.
    spare = n * high - cost
    g = gcd(v, high)
    common = gcd(u, g)
    if cost % common:
        return False
    step = g // common
    first = (cost // common * pow(u // common, -1, step)) % step if step > 1 else 0
    last = min(cost // u, spare // (high - u))
    if first > last:
        return False
    count = (last - first) // step + 1

    # x = first + step*i. All possible y have form start + drift*i + period*j.
    period = high // g
    inverse = pow(v // g, -1, period)
    start = ((cost - u * first) // g * inverse) % period
    drift = (-(u // common) * inverse) % period

    # y <= min((cost-u*x)/v, (spare-(high-u)*x)/(high-v)).
    # The second limit is tighter until cost-u*x <= v*(n-x).
    gap = cost - v * n - (u - v) * first
    stride = (u - v) * step
    cut = min(count, max(0, (gap + stride - 1) // stride))

    def upper(begin, end, budget, x_price, y_price):
        slope = -x_price * step - y_price * drift
        intercept = budget - x_price * first - y_price * start
        return _floor_sum(end - begin, y_price * period, slope, intercept + slope * begin)

    # Count integer j in the closed interval for y. Each term is nonnegative.
    valid = count + _floor_sum(count, period, drift, start)
    valid += upper(0, cut, spare, high - u, high - v)
    valid += upper(cut, count, cost, u, v)
    return valid > 0


def matches_prints(prices_fen: list[int], shares: int, amount_fen: int) -> bool:
    """Test one to four known executions, each with a positive integer size."""
    if (not 1 <= len(prices_fen) <= 4
            or any(type(v) is not int or v <= 0 for v in (*prices_fen, shares, amount_fen))):
        return False
    low, high = min(prices_fen), max(prices_fen)
    n = shares - len(prices_fen)
    cost = amount_fen - sum(prices_fen) - low * n
    width = high - low
    if n < 0 or not 0 <= cost <= n * width:
        return False
    if not width or cost % width == 0:
        return True
    middle = sorted({p - low for p in prices_fen if low < p < high})
    if not middle:
        return False
    if len(middle) == 1:
        price, = middle
        g = gcd(price, width)
        if cost % g:
            return False
        # The smallest nonnegative interior allocation uses the least of
        # both budgets. If it fails, all larger solutions fail as well.
        period = width // g
        x = cost // g * pow(price // g, -1, period) % period
        return price * x <= cost and (width - price) * x <= n * width - cost
    return _two_interiors(n, cost, width, middle[1], middle[0])
