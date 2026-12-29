"""Post-event limits only for one unrestricted, CSDC-paid Shenzhen A-share position."""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal as D, localcontext

from app.backtest.cash_fees import CENT, money
from scripts.ingest.collect_sz_grants import Grant, digest, validate

VERSION = "sz_unrestricted_grant_bounds_v1"


@dataclass(frozen=True, slots=True)
class Bounds:
    symbol: str
    ex_date: date
    held: int
    theoretical: D
    floor: int
    ceil: int
    basis: D
    gross: D
    old_gross: D
    cash_delta: D
    proof_sha256: str
    sha256: str
    research_only: bool = True
    individual_credit_verified: bool = False


def bounds(proof: Grant, held: int) -> Bounds:
    """Use the entire record-close balance, never separate trading lots.

    floor and ceil are possible additions, not final balances. basis is the
    unrounded cash product; it makes no determination of tax or tax lots.
    """
    with localcontext(prec=34):
        validate(proof)
        if type(held) is not int or not 0 < held <= proof.unrestricted:
            raise ValueError("expected a positive whole record-date holding")
        theoretical = held * proof.transfer_ratio
        low = int(theoretical)
        high = int(theoretical.to_integral_value(rounding=ROUND_CEILING))
        basis = held * proof.cash_per_share
        # CSDC Shenzhen issuer guide 2.5.4(9): discard sub-cent amounts per shareholder.
        gross = basis.quantize(CENT, ROUND_DOWN)
        prior = money(held * proof.action[4])
        if (
            not 0 <= low <= theoretical <= high <= low+1 or not 0 <= basis-gross < CENT
            or proof.record_date >= proof.ex_date
            or not proof.listed_date == proof.ex_date == proof.payment_date
        ):
            raise ValueError("unreconciled entitlement estimate")
        fingerprint = digest([
            VERSION, proof.sha256, held, str(theoretical), low, high, str(basis), str(gross),
            str(prior), str(gross-prior),
        ])
        return Bounds(
            proof.symbol, proof.ex_date, held, theoretical, low, high,
            basis, gross, prior, gross-prior, proof.sha256, fingerprint,
        )
