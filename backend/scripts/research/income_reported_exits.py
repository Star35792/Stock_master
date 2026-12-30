"""Separate current-filing comparisons. Never rewrite the earlier fiscal year."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

from scripts.ingest import annual_issuer_market as issuer, income_reported_pairs
from scripts.research import disclosed_stock_market as firms, income_filings as filings

PLAN = "20261229-2121-income-comparisons-plan"
PLAN_SHA = "b8a96e8c681efa1b8564b48735c97cc73e6c8b711bf7c52b88f7069e60ed9b52"
TARGETS = frozenset(
    (symbol, year)
    for symbol, years in (
        ("600028.SH", (2020, 2021)),
        ("601857.SH", (2023, 2024)),
        ("601088.SH", (2022, 2023, 2024, 2025)),
    )
    for year in years
)
ARMS = {"OSR": filings.exits.ORDINARY, "OPR": filings.exits.ORDINARY_CONTROL}


def originals(panel):
    found = {}
    for when, menu in panel.items():
        if menu.day != when:
            raise ValueError("different observation date")
        for symbol, row in menu.reports.items():
            key = symbol, row.year
            if key not in TARGETS:
                continue
            if (
                row.day >= when
                or symbol != row.symbol
                or row.prior
                or row != found.setdefault(key, row)
            ):
                raise ValueError("changed original or previously accepted comparison")
    return {key: item for key, item in found.items() if item.level}


def load(panel):
    doc = Path(__file__).resolve().parents[3] / "aiDoc" / "research" / f"{PLAN}.md"
    if sha256(doc.read_text(encoding="utf8").encode()).hexdigest() != PLAN_SHA:
        raise ValueError("changed plan for reported comparisons")
    base = originals(panel)
    with issuer._guard():
        directory, proof = issuer.issuer.catalog(tuple(sorted(firms.scope.read(firms.SCOPE))))
        _, _, available, _ = issuer.issuer.existing(directory)
    if proof[
        "selection"
    ] != "9ff242f788b85f04d78d632ef02b31434b414e12ada59091c013c4dd409982b1" or any(
        available.get(key) != [row.batch_id] for key, row in base.items()
    ):
        raise ValueError("different annual directory or original receipt")
    return income_reported_pairs.load(base, directory={k: directory[k] for k in base})


def _compare(day, row, pair):
    identity = ("symbol", "year", "day", "batch_id", "sha256")
    if (
        any(getattr(row, k) != getattr(pair, k) for k in identity)
        or pair.profit != row.parent_holder_net_profit
        or pair.cash != row.act_cash_flow_net
        or day <= pair.day
        or row.prior
    ):
        raise ValueError("different comparison source or date")
    prior = {filings.ordinary.PARENT: pair.prior_profit, filings.ordinary.CASH: pair.prior_cash}
    return filings.change(replace(row, prior={row.year - 1: prior}))


def project(joint, ordinary, pairs):
    """A replacement can exist only on dates when that exact original is visible."""
    base = originals(ordinary)
    if pairs.keys() != base.keys() or list(joint) != list(ordinary):
        raise ValueError("incomplete comparison panel")
    changes, summary = {}, []
    for symbol, year in sorted(TARGETS - base.keys()):
        summary.append(dict(symbol=symbol, year=year, eligible=False, gap="no_usable_original"))
    for key, row in sorted(base.items()):
        pair = pairs[key]
        first = next(day for day, m in ordinary.items() if m.reports.get(key[0]) == row)
        value = _compare(first, row, pair)
        if value is not None:
            changes[key] = value
        summary.append(
            dict(
                symbol=pair.symbol,
                year=pair.year,
                day=pair.day,
                first=first,
                batch=pair.batch_id,
                document=pair.sha256,
                profit=pair.profit,
                column=pair.prior_column,
                observed=pair.observed_at_utc,
                notice=pair.exchange_id,
                exchange_batch=pair.exchange_batch,
                request_sha256=pair.request_sha256,
                profit_pages=pair.profit_pages,
                cash_pages=pair.cash_pages,
                prior_profit=pair.prior_profit,
                cash=pair.cash,
                prior_cash=pair.prior_cash,
                eligible=value is not None,
                gap="nonpositive_comparison" if value is None else None,
                profit_down=value.profit_down if value else None,
                confirmed=value.confirmed if value else None,
            )
        )
    projected = {}
    for day, menu in joint.items():
        shifted = dict(menu.filings)
        for symbol, row in ordinary[day].reports.items():
            item = changes.get((symbol, row.year))
            if item is None:
                continue
            if symbol in shifted or not filings.entry._usable(item, symbol, day, "ordinary"):
                raise ValueError("unexpected comparison substitution")
            shifted[symbol] = item
        projected[day] = replace(menu, filings=MappingProxyType(shifted))
    return MappingProxyType(projected), summary
