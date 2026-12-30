"""Ex-post, eight-report sensitivity projection. Never update the standard prior columns."""

from dataclasses import dataclass
from datetime import UTC, date
from decimal import Context, Decimal, localcontext

from app.data_sources import annual_group_summary as group, annual_report_text as annual
from scripts.ingest import annual_issuer_market as issuer

# First editions already present in the independently screened ordinary market.
# The label describes the *previous* year. Shenhua FY24 restates only year minus two.
_SCOPE = {
    ("600028.SH", 2020): (29498, "adjusted", group._sinopec),
    ("600028.SH", 2021): (29499, "adjusted", group._sinopec),
    ("601088.SH", 2022): (30726, "restated", group._shenhua),
    ("601088.SH", 2023): (30727, "restated", group._shenhua),
    ("601088.SH", 2024): (30728, "single", group._shenhua),
    ("601088.SH", 2025): (30729, "restated", group._shenhua),
    ("601857.SH", 2023): (31036, "restated", group._petrochina),
    ("601857.SH", 2024): (31037, "restated", group._petrochina),
}
_PROFIT, _CASH = issuer.COMPARABLE


@dataclass(frozen=True, slots=True)
class Pair:
    symbol: str
    year: int
    day: date
    batch_id: int
    sha256: str
    profit: Decimal
    prior_profit: Decimal
    cash: Decimal
    prior_cash: Decimal
    observed_at_utc: str
    exchange_id: str
    exchange_batch: int
    request_sha256: str
    profit_pages: tuple[int, ...]
    cash_pages: tuple[int, ...]
    prior_column: str


def _comparisons(text, item):
    """Authenticate the standard result before inspecting the same printed YoY bases."""
    symbol, year = item.symbol, item.year
    report = group.parse(text, symbol, year, announced=item.day)
    if report.prior or any(getattr(report, k) != getattr(item, k) for k in issuer.CURRENT):
        raise ValueError("changed ordinary annual amounts or comparison policy")
    _, column, reader = _SCOPE[symbol, year]
    pages = group._pages(text, symbol, year)
    lines = [
        annual._Line(n, line, annual._compact(line))
        for n, page in enumerate(pages, 1)
        for line in page.splitlines()
        if line.strip()
    ]
    # The issuer-specific reader checks order, units, basis, printed changes and
    # bridges. After removing the change cell, cell 1 is the exact denominator.
    # Cell 2 can still belong to that same year. Do not populate Report.prior.
    with localcontext(Context(prec=48)):
        rows, comparable = reader(lines, year)
    if comparable or any(
        rows[k][0][0] != getattr(report, k) or rows[k][1] != report.pagenos[k]
        for k in issuer.CURRENT
    ):
        raise ValueError("different annual comparison table")
    return rows[_PROFIT][0][1], rows[_CASH][0][1], report.pagenos, column


def _pair(item, event, cap):
    if (
        event.status != "matched"
        or (event.symbol, event.year, event.day) != (item.symbol, item.year, item.day)
        or not event.official_id
        or type(event.official_batch) is not int
        or event.official_batch <= 0
        or any(q.params.get("audit_only_copy") for q in event.files)
        or cap.request.params.get("review")
        or cap.request.params.get("historical_name")
    ):
        raise ValueError("unverified annual notice or issuer route")
    body, identity, _, _ = issuer.filing(event, cap)
    if identity != item.sha256:
        raise ValueError("different annual original")
    prior_profit, prior_cash, pages, column = _comparisons(annual.extract(body), item)
    profit, cash = item.parent_holder_net_profit, item.act_cash_flow_net
    # Keep the printed figures even if nonpositive. Eligibility is decided by
    # the ordinary change rule so a valid gap does not erase other issuers.
    return Pair(
        item.symbol,
        item.year,
        item.day,
        item.batch_id,
        identity,
        profit,
        prior_profit,
        cash,
        prior_cash,
        cap.observed.astimezone(UTC).isoformat(),
        event.official_id,
        event.official_batch,
        cap.request.key,
        pages[_PROFIT],
        pages[_CASH],
        column,
    )


def load(originals, *, directory) -> dict[tuple[str, int], Pair]:
    """Read only the pinned PDFs. The caller keeps the original daily visibility mask."""
    batches = {}
    for key, item in originals.items():
        if (
            key not in _SCOPE
            or key != (item.symbol, item.year)
            or item.batch_id != _SCOPE[key][0]
            or key not in directory
            or item.prior
        ):
            raise ValueError("wrong annual comparison scope or edition")
        batches[item.batch_id] = key
    result = {}
    for batch, cap in issuer._read(tuple(sorted(batches))):
        if batch not in batches:
            raise ValueError("unexpected annual comparison receipt")
        key = batches.pop(batch)
        result[key] = _pair(originals[key], directory[key], cap)
    if batches:
        raise ValueError("missing annual comparison receipt")
    return result
