"""Turnover-weighted distribution of 60 relative closes, for one settled observation."""

from datetime import UTC, date, datetime
from fractions import Fraction

from scripts.research import (
    stock_candle_snapshot as candles,
    stock_path_snapshot as market,
    stock_peer_turnover as turnover,
    stock_peer_window as peers,
    stock_reference_price as rates,
)
from scripts.research.observation_precision import rounded_root, value24

VERSION = "stock_turnover_distribution_v1"
WINDOW = 60


def _scores(moves):
    """Rebase each earlier close to the last day's scale via the intervening moves."""
    ratio = Fraction(1)
    scores = [Fraction()]
    for move in reversed(moves[1:]):
        change = move.close_return
        if change is None or change <= -1:
            return []
        ratio /= 1 + change
        scores.append(1 - ratio)
    return scores[::-1]


def _distribution(scores, turnover_rates, issue=None):
    result = dict(
        status="blocked", reason=issue or "incomplete_window", positive_weight_days=None,
        weight_mass=None, residual_weight=None, arc=None, vrc=None, src=None, krc=None,
    )
    if issue or len(scores) != WINDOW or len(turnover_rates) != WINDOW or None in turnover_rates:
        return result
    if any(type(s) is not Fraction or s >= 1 for s in scores) or scores[-1] != 0:
        return dict(result, reason="invalid_relative_close")
    if any(type(x) is not Fraction or not 0 <= x <= 1 for x in turnover_rates):
        return dict(result, reason="invalid_turnover_fraction")
    # The current observation is exposed only to *subsequent* turnover.
    residual = Fraction(1)
    weights = []
    for rate in reversed(turnover_rates):
        weights.append(rate * residual)
        residual *= 1-rate
    mass = 1-residual
    result.update(
        weight_mass=value24(mass), residual_weight=value24(residual),
        positive_weight_days=sum(w > 0 for w in weights),
    )
    if not mass:
        return dict(result, reason="zero_weight_mass")
    points = [(s, w/mass) for s, w in zip(scores, reversed(weights), strict=True) if w]
    mean = sum(s*w for s, w in points)
    # Follow the source convention for all three central moments.
    correction = Fraction(WINDOW, WINDOW-1)

    def central(order):
        return correction * sum(w * (s-mean)**order for s, w in points)

    variance = central(2)
    result.update(arc=value24(mean), vrc=value24(variance))
    if not variance:
        return dict(result, status="partial", reason="zero_dispersion")
    third = central(3)
    magnitude = rounded_root(third**2 / variance**3, 24)
    return dict(
        result, status="ok", reason=None,
        src=str(magnitude.copy_negate() if third < 0 else magnitude),
        krc=value24(central(4) / variance**2),
    )


def _scope():
    return dict(
        version=VERSION, window=WINDOW, research_only=True, diagnostic_only=True, ex_post=True,
        execution_eligible=False, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, adjust_type="none",
        native_basis="market.daily_bar.turnover_rate / 100",
        proxy_basis="volume / matched research.valuation_history.free_shares_a",
        price_basis="one_minus_rebased_close_over_last_close", moment_correction="60/59",
    )


def snapshot(db, ref, layers, release):
    peers.check_sample(ref, 1, WINDOW)
    audit = datetime.now(UTC)
    valuations, issue, valuation_layers = rates._load_shares(db, ref, release)
    panels, inputs = {}, []
    for proof, rows in candles.candle_windows(
        db, ref, layers, release, VERSION, include_turnover=True,
    ):
        details, moves, native, proxy = turnover._stock(proof, rows, valuations, issue, audit)
        if [move.day for move in moves] != ref.days:
            raise market.InputIssue("inconsistent_calendar")
        inputs.append(details)
        scores = [] if details["price_gaps"] else _scores(moves)
        observed = _distribution(scores, [native.get(d) for d in ref.days])
        derived = _distribution(scores, [proxy.get(d) for d in ref.days], issue)
        panels[proof["symbol"]] = dict(
            status=peers.status((observed["status"], derived["status"])),
            native=observed, turnover_proxy=derived,
        )
    if list(panels) != ref.symbols or len(inputs) != len(ref.symbols):
        raise market.InputIssue("inconsistent_sample")
    return dict(
        **_scope(), as_of=ref.days[-1], start=ref.days[0], release=release,
        layers=[p.parents[1].name for p in layers], valuation_layers=valuation_layers,
        valuation_issue=issue, calendar_shortfall=WINDOW-len(ref.days),
        calendar_sha256=market._digest(ref.days), inputs_sha256=market._digest([VERSION, inputs]),
        status=peers.status(p["status"] for p in panels.values()), inputs=inputs, panels=panels,
    )


def read(as_of: date, symbols: list[str], release: str | None = None):
    return candles.read_window(
        as_of, symbols, release, history=WINDOW, build=snapshot, require_full_days=True,
    )


def main(argv=None):
    return peers.run(__doc__, read, _scope, argv)


if __name__ == "__main__":
    raise SystemExit(main())
