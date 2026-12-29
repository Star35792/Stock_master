"""Direct half-up presentation of rational measurements; no intermediate display rounding."""

from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from math import isqrt


def _render(value):
    # Use the same spelling even when a large common scale survives a fit.
    value = value.normalize()
    return format(value, "f" if 0 <= value.adjusted() < 24 else "g")


def ratio24(numerator, denominator):
    # The common integer scale may have thousands of digits. Keep at least
    # the 25 leading digits: for half-up rounding to 24, the rest cannot matter.
    if denominator <= 0:
        raise ValueError("expected a positive denominator")
    if not numerator:
        return "0"
    if max(numerator.bit_length(), denominator.bit_length()) <= 1024:
        with localcontext(Context(prec=24, rounding=ROUND_HALF_UP)):
            return _render(Decimal(numerator)/Decimal(denominator))
    delta = denominator.bit_length() - abs(numerator).bit_length()
    shift = 27 + delta * 30103 // 100000  # initial estimate using log10(2)
    n = abs(numerator) * 10**max(shift, 0)
    d = denominator * 10**max(-shift, 0)
    while n < 10**24 * d:
        n *= 10
        shift += 1
    digits = n // d
    with localcontext(Context(prec=24, rounding=ROUND_HALF_UP)):
        value = Decimal(-digits if numerator < 0 else digits).scaleb(-shift)
        return _render(value)


def value24(x):
    if x is None:
        return None
    return ratio24(x.numerator, x.denominator)


def rounded_root(value, digits=36):
    """Round a rational square root directly to the requested significant digits."""
    if type(digits) is not int or not 1 <= digits <= 96 or value < 0:
        raise ValueError("invalid root or display precision")
    if not value:
        return Decimal(0)
    n, d = value.numerator, value.denominator
    order = (Decimal(n).adjusted() - Decimal(d).adjusted()) // 2
    shift = digits - 1 - order
    n *= 10**max(0, 2*shift)
    d *= 10**max(0, -2*shift)
    if n < d * 10**(2*digits-2):  # the quotient's leading digit was one place lower
        n *= 100
        shift += 1
    below = isqrt(n // d)
    rounded = below + (4*n >= d*(2*below+1)**2)
    with localcontext(Context(prec=digits, rounding=ROUND_HALF_UP)):
        return Decimal(rounded).scaleb(-shift).normalize()
