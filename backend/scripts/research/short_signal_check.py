"""Cross-check the sealed short research paths. No prices fetched and no archive overwritten."""

import gzip
import json
from calendar import monthrange
from collections import Counter
from datetime import date
from decimal import Decimal as D
from hashlib import sha256

from scripts.research import short_signal_pairs as pairs

run = pairs.run
book = run.book


def deadline(d):
    year, month = (d.year+1, 1) if d.month == 12 else (d.year, d.month+1)
    return date(year, month, min(d.day, monthrange(year, month)[1]))


def decision(name, evidence):
    industry, strength, ratio, adjusted, shock, others, market = evidence
    if name.startswith("M"):
        name = "B"  # Count controls draw from B, independent of the tested evidence.
    active = (
        adjusted is not None and shock is not None
        and D(ratio) > 1 and D(adjusted) > 0 and D(shock) > 0
    )
    strong = D(strength) > D(others) > max(D(market), D())
    return bool(
        industry and D(strength) > 0 and ("L" not in name or active)
        and ("I" not in name or strong)
    )


def examine(row):
    """Rebuild complete representative trades from decisions, orders and the dated fee rule."""
    trace = row["trace"]
    daily, orders, fills = trace["daily"], trace["orders"], trace["fills"]
    equity = [r[1] for r in daily]
    if any(run.panel.digest(x) != row[k+"_sha256"] for k, x in (
        ("equity", equity), ("orders", orders), ("fills", fills),
    )):
        raise ValueError("representative archive hashes disagree")
    if not pairs.valid(row):
        return []
    days = [date.fromisoformat(r[0]) for r in daily]
    ordinal = {r[0]: i for i, r in enumerate(daily)}
    fresh = book.ledger.metrics.summarize(days, list(map(D, equity)), [D(r[3]) for r in daily])
    if any(fresh[k] != D(row[k]) for k in (
        "total", "drawdown", "cagr", "exposure", "flat_days", "final",
    )) or fresh["sharpe"] != (None if row["sharpe"] is None else D(row["sharpe"])):
        raise ValueError("inconsistent close metrics")
    for _, nav, cash, stock, funds, due in daily:
        if D(funds) or D(due) or D(nav) != D(cash)+D(stock) or min(D(cash), D(stock)) < 0:
            raise ValueError("invalid close composition")
    new, exits = {}, {}
    for kind, d, *fields in trace["events"]:
        if kind == "screen":
            queue, signals = fields
            elapsed = ordinal[d]-row["offset"]
            if (elapsed < 0 or elapsed % 5 or ordinal[d] >= len(days)-5
                    or not signals.keys() <= set(queue) or len(queue) != len(set(queue))
                    or len(queue) > 16):
                raise ValueError("off-schedule entry")
            for symbol, values in signals.items():
                if not decision(row["name"], values):
                    raise ValueError("entry evidence mismatch")
                new[d, symbol] = values
        if kind == "exit":
            symbol, reason, bought, due, *_ = fields
            if due != str(deadline(date.fromisoformat(bought))) or (bought, symbol) in exits:
                raise ValueError("unexplained or reset position deadline")
            exits[bought, symbol] = (d, reason)
    submitted = {(r[1], r[2]): r for r in orders}
    completed = {(r[1], r[2]) for r in fills}
    rejected = [r for r in orders if (r[1], r[2]) not in completed]
    if (len(submitted) != len(orders) or len(completed) != len(fills)
            or rejected != trace["rejected"] or len(fills) != row["trades"]):
        raise ValueError("missing, duplicate or unresolved orders")
    for signal, opened, symbol, n, _, _, _ in orders:
        if (ordinal[opened] != ordinal[signal]+1 or not n
                or (n > 0 and ((signal, symbol) not in new or n % 100))):
            raise ValueError("invalid next-open timing or lot")
    fees, inventory, rounds = Counter(), {}, []
    costs = tariff(row["fee"])
    for signal, opened, s, n, limit, price, fee, change, cash, source, second in fills:
        order = submitted[opened, s]
        if (order[:5] != [signal, opened, s, n, limit] or source != order[6] or second
                or D(cash) < 0 or D(change) < -D(order[5])
                or (D(price)-D(limit))*n > 0):
            raise ValueError("fill diverged from frozen order")
        quote = costs.quote(
            run.venue.asset(s), date.fromisoformat(opened), "buy" if n > 0 else "sell",
            D(price), abs(n),
        )
        if D(fee) != quote.total_cost or D(change) != quote.cash_change:
            raise ValueError("dated cash tariff mismatch")
        fees.update({k: getattr(quote, k) for k in book.ledger.FEES})
        if n > 0:
            if s in inventory or len(inventory) >= book.orders.SEATS:
                raise ValueError("illegal add-on or too many seats")
            inventory[s] = (opened, signal, n, price, new[signal, s], D(change))
        else:
            bought, pick, quantity, entry, proof, debit = inventory.pop(s)
            first_exit, reason = exits[bought, s]
            if (not bought <= first_exit <= signal < opened
                    or date.fromisoformat(opened) > deadline(date.fromisoformat(bought))
                    or quantity > -n):
                raise ValueError("sale precedes intent or exceeds time limit")
            rounds.append(dict(
                symbol=s, signal=pick, bought=bought, entry=entry, quantity=quantity,
                exit_intent=first_exit, sold=opened, sale=price, sold_quantity=-n, reason=reason,
                sessions=ordinal[opened]-ordinal[bought],
                days=(date.fromisoformat(opened)-date.fromisoformat(bought)).days,
                evidence=proof, cash_ex_dividends=debit+D(change),
            ))
    if (inventory or any(fees[k] != D(v) for k, v in row["fees"].items())
            or len(rounds) != len(exits) or Counter(r["reason"] for r in rounds) != row["exits"]
            or sum(r["days"] for r in rounds) != row["days_held"]
            or sum(r["sessions"] for r in rounds) != row["audit"].get("held_sessions", 0)
            or sum((r["cash_ex_dividends"] for r in rounds), D())
            + D(row["stock_gross"])-D(row["tax"]) != D(row["final"])-book.ledger.INITIAL):
        raise ValueError("round trip totals do not reconcile")
    return rounds


def tariff(fee):
    if fee not in book.FEES:
        raise ValueError("unknown fee scenario")
    return book.NoImpact.tariffs[0] if fee == "F" else book.Account.tariffs[fee == "stress"]


def verify(receipt, original):
    prior = json.loads((run.FOLDER / "20261229-2214-short-term-factors.json").read_bytes())
    if (receipt["research_only"] is not True or receipt["automatic_promotion"] is not False
            or receipt["snapshot"] != 131 or receipt["version"] != run.VERSION
            or receipt["plan_sha256"] != sha256(run.PLAN.read_bytes()).hexdigest()
            or receipt["code"] != run.identity() or tuple(receipt["original"]) != run.legacy.SOURCE
            or receipt["source"] != prior["source"] or prior["snapshot"] != 131
            or any(receipt["factors"]["comparable"][k] != v for k, v in prior["census"].items())
            or receipt["issuer"] != run.study.PRICE_PROOF
            or receipt["fund_receipts"] != run.venue.RECEIPTS
            or D(receipt["initial"]) != 50000):
        raise ValueError("invalid study provenance")
    models = (book.NoImpact.tariffs[0], *book.Account.tariffs)
    for fee, model in zip(book.FEES, models, strict=True):
        stated = receipt["tariffs"][fee]
        if (stated["stock"] != model.contract()["stock"]
                or stated["impact_bps"] != str(model.impact_bps)):
            raise ValueError("unexpected personal tariff")
    if len(receipt["accounts"]) != 7:
        raise ValueError("incomplete windows")
    summaries, rounds = [], {}
    for j, (section, old) in enumerate(zip(
        receipt["accounts"], run.legacy.periods(original["result"]), strict=True,
    )):
        rows = pairs.table(section, old)
        summaries.append(rows)
        for (name, sup, fee, i), row in rows.items():
            if name in pairs.CONTROL:
                continue
            if "trace" in row:
                rounds[name, sup, fee, i] = examine(row)
            if not pairs.valid(row):
                if not row.get("blocked"):
                    raise ValueError("missing reason for disqualification")
                continue
            n = row["trades"]
            if (row["completed_closes"] != section["sessions"] or D(row["pending_tax"])
                    or row["audit"].get("max_days", 0) > 31
                    or sum(row["sources"].values()) != n or n != 2*sum(row["exits"].values())
                    or n != 2*row["audit"].get("bought", 0)
                    or row["audit"].get("orders", 0) != n + row["audit"]["rejected_buys"]
                    + row["audit"]["rejected_sales"]):
                raise ValueError(f"inconsistent completed account {j, name, sup, fee, i}")
    expected = {
        (n, sup, fee, 0)
        for n in run.PRIMARY for sup in (False, True) for fee in ("base", "F")
    }
    if set(rounds) != expected:
        raise ValueError("missing trace evidence")
    return summaries, rounds


def load(path, checksum):
    if path.stat().st_size > run.LIMIT:
        raise ValueError("oversized receipt")
    blob = path.read_bytes()
    if sha256(blob).hexdigest() != checksum:
        raise ValueError("invalid account checksum")
    receipt = json.loads(gzip.decompress(blob))
    return receipt, *verify(receipt, run.legacy.source())
