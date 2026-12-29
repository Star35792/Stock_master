"""Matched original 1525/1532 accounts. No data access, order entry or promotion.

All deltas are personal minus legacy. Net is terminal equity in CNY, turnover
uses the account's own mean equity, and signed drawdown improves toward zero.
Friction includes cash impact. The separate fixed_commission_saving is legacy
minus personal commission on the *legacy* executions only. It is never added
to the change in net equity. Matching trades do not imply matching orders.
Matching holdings refer only to quantities at the final close.
"""

import re
from datetime import date
from decimal import Context, Decimal as D, DecimalException, Inexact, localcontext
from statistics import mean

from scripts.research import (
    compare_mixed_pairs as report,
    main_board_price_panel as panel,
    mixed_cash_account as account,
    mixed_cash_orders as orders,
    replay_mixed_accounts as base,
)

VERSION = "mixed_cost_comparison_v1"
SOURCE = "mixed_three_policies_v1"
PLAN = "51af80f"
NAMES = frozenset((
    "old", "inc_combo", "inc_round", "turn", "fee", "round_turn", "round_fee",
    "turn_fee", "round_turn_fee", "steady", "breadth", "industry", "steady_breadth_industry",
))
TICK = D("0.001")
SHA = re.compile("[0-9a-f]{64}")
pairs = report.pairs
number = pairs._number
digest = report._digest


def _executions(fills):
    """Compare the day's actual fills by symbol, irrespective of logging order or price scale."""
    records = []
    for _, day, symbol, n, _, px, *_ in fills:
        price = number(px)
        if type(n) is not int or not n or not orders.asset(symbol).valid_price(price):
            raise ValueError("invalid execution quantity or price")
        records.append((str(day), symbol, n, str(price.quantize(TICK))))
    records.sort()
    if any(a[:2] == b[:2] for a, b in zip(records[:-1], records[1:], strict=True)):
        raise ValueError("multiple executions on the same symbol and date")
    return records


def execution_sha256(fills):
    """Hash the date, symbol, signed quantity and opening price without any cash fields."""
    return digest(_executions(fills))


def holdings_sha256(holdings):
    """Hash a final symbol-to-shares mapping, independent of marks and cash balances."""
    if any(type(n) is not int or n <= 0 for n in holdings.values()):
        raise ValueError("invalid terminal share count")
    return digest(sorted(holdings.items()))


def _batches(legacy, personal):
    # Carried inventory can change which symbols are loaded, never the observed dates.
    sessions, changed, previous = 0, 0, ""
    for a, b in zip(legacy["batches"], personal["batches"], strict=True):
        if (
            any(a[k] != b[k] for k in ("start", "end", "sessions"))
            or any(type(v["sessions"]) is not int for v in (a, b))
            or not 1 <= a["sessions"] <= 60 or not previous < a["start"] <= a["end"]
            or any(not SHA.fullmatch(v["stock_universe"]) for v in (a, b))
        ):
            raise ValueError("inconsistent market batch coverage")
        if a["stock_universe"] == b["stock_universe"]:
            if digest(a) != digest(b):
                raise ValueError("different evidence for the same universe")
        else:
            changed += 1
        previous = a["end"]
        sessions += a["sessions"]
    c = legacy["continuous"]
    if (
        sessions != c["sessions"] or previous != c["end"]
        or legacy["batches"][0]["start"] != c["start"]
    ):
        raise ValueError("incomplete batch calendar")
    return changed


def _identity(legacy, personal, name, interval):
    rules = []
    for result, tariff, models in (
        (legacy, "legacy", orders.TARIFFS), (personal, "huaxin", orders.HUAXIN),
    ):
        control = "old" if name != "old" else "inc_combo"
        report._check(result, name, control, interval, schedule=tariff)
        proof = result["rules"].copy()
        if (
            result["version"] != SOURCE or result["plan"] != PLAN
            or frozenset(result["names"]) != NAMES
            or "non_subscription" in result or proof.pop("tariff") != tariff
            or proof["plan"] != PLAN or digest(proof["panel"]) != proof["panel_sha256"]
            or result["costs"] != [model.contract() for model in models]
            or digest(result["data"]) != panel.INPUT_SHA
            or result["issuer"]["sha256"] != base.PRICE_PROOF
            or result["fill_version"] != orders.VERSION or result["book_version"] != account.VERSION
        ):
            raise ValueError("unexpected original study, data or brokerage")
        rules.append(digest(proof))
    if rules[0] != rules[1] or any(
        digest(legacy.get(k)) != digest(personal.get(k))
        for k in ("names", "issuer", "original_plan", "scale_witness")
    ):
        raise ValueError("different study rules or source evidence")
    return rules[0], _batches(legacy, personal)


def _costs(row):
    fees = {k: number(v) for k, v in row["fees"].items()}
    friction, turnover = number(row["friction"]), number(row["turnover"])
    audit = row["audit"]
    counts = [audit.get(k+"_trades", 0) for k in ("stock", "fund")]
    n = row["trades"]
    if (
        fees.keys() != set(account.FEES) or min(fees.values()) < 0
        or sum(fees.values()) != friction or turnover < 0
        or any(type(x) is not int or x < 0 for x in [n, *counts]) or sum(counts) != n
        or bool(n) != bool(turnover) or bool(n) != bool(fees["commission"])
        or number(row["stock_pnl"])+number(row["fund_pnl"]) != number(row["final"])-account.INITIAL
        or any(not SHA.fullmatch(row[k+"_sha256"]) for k in ("execution", "holdings"))
        or not n and (
            friction or number(row["final"]) != account.INITIAL
            or row["execution_sha256"] != digest([]) or row["holdings_sha256"] != digest([])
        )
    ):
        raise ValueError("invalid completed-account costs or executions")
    return dict(
        net=number(row["final"])-account.INITIAL, commission=fees["commission"],
        fees=friction-fees["impact"], friction=friction, trades=D(n), turnover=turnover,
        total=number(row["total"]), drawdown=number(row["drawdown"]),
        sharpe=None if row["sharpe"] is None else number(row["sharpe"]),
    )


def _scan(result, name, interval):
    clocks, subsets = [], []
    for w, window in enumerate([result["continuous"], *result["windows"]]):
        rows, sessions = window["accounts"], window["sessions"]
        grid = pairs._grid(rows, result["names"])
        spans = [(int(a[:4]), a, b, n) for a, b, n in report.YEARS[w]]
        first, subset = {}, {}
        for row in rows:
            arm, freq, i = row["name"], row["interval"], row["offset"]
            extra, stress = row["supplemental"], row["stress"]
            outcome = grid[arm, freq, extra, stress][i]
            blocked = report._returns(row, outcome, spans, sessions) is None
            traced = not blocked and w in (0, 6) and not i and not stress
            if (
                first.setdefault(i, row["first_signal"]) != row["first_signal"]
                or traced != ("trace" in row) or "verified_declines" in row
                or not blocked and not extra and row["declined"] != 0
                or blocked and any(k in row for k in ("fees", "friction", "trades", "turnover"))
            ):
                raise ValueError("different first signals, traces or original account scope")
            if arm == name and freq == interval:
                subset[extra, stress, i] = row, None if blocked else _costs(row)
        clocks.append([
            window["start"], window["end"], sessions, window["calendar_sha256"],
            [first[i] for i in pairs.OFFSETS], spans,
        ])
        subsets.append(subset)
    if digest(clocks) != report.CLOCK:
        raise ValueError("different mixed-account calendar or actual starts")
    return subsets


def _trace(row, window, models):
    """Reprice both traces exactly, retaining no daily rows or transactions in the result."""
    trace = row["trace"]
    fills, daily = trace["fills"], trace["daily"]
    days, values = [], []
    for day, value, cash, stock, fund, due in daily:
        net, money, stock, fund, due = map(number, (value, cash, stock, fund, due))
        if (
            days and day <= days[-1] or net <= 0 or min(money, stock, fund, due) < 0
            or net != money+stock+fund+due or not days and money != account.INITIAL
        ):
            raise ValueError("unreconciled daily balances")
        days.append(day)
        values.append(value)
    holdings = {s: n for s, (n, _) in trace["holdings"].items()}
    held = sum(n*number(px) for n, px in trace["holdings"].values())
    records = _executions(fills)
    if (
        len(days) != window["sessions"] or digest(days) != window["calendar_sha256"]
        or digest(values) != row["equity_sha256"] or number(values[-1]) != number(row["final"])
        or number(row["cash"]) != money or held != stock+fund
        or len(fills) != row["trades"] or digest(fills) != row["fills_sha256"]
        or digest(records) != row["execution_sha256"]
        or holdings_sha256(holdings) != row["holdings_sha256"]
    ):
        raise ValueError("inconsistent trace, execution or final holdings digest")
    prior = dict(zip(days[1:], days[:-1], strict=True))
    fees = dict.fromkeys(account.FEES, D())
    traded = revised = D()
    last = days[0]
    stock_trades = 0
    with localcontext(Context(prec=28)):
        for signal, day, s, n, _, px, friction, change, _, _, _ in fills:
            asset = orders.asset(s)
            args = asset, date.fromisoformat(day), "buy" if n > 0 else "sell", number(px), abs(n)
            quote = models[0].quote(*args)
            if (
                day not in prior or prior[day] != signal or day < last
                or number(friction) != quote.total_cost
                or number(change) != quote.cash_change
            ):
                raise ValueError("unverified fill price, time or transaction cost")
            last = day
            for k in fees:
                fees[k] += getattr(quote, k)
            traded += quote.amount
            stock_trades += asset.kind == "stock"
            revised += orders.HUAXIN[0].quote(*args).commission
        turnover = traded/mean(map(number, values))
    if (
        any(number(row["fees"][k]) != v for k, v in fees.items())
        or turnover != number(row["turnover"])
        or stock_trades != row["audit"].get("stock_trades", 0)
    ):
        raise ValueError("trace costs or turnover do not reconcile")
    return records, holdings, fees["commission"], revised


def _zero(window, a, b, extra, included):
    old = _trace(a, window, orders.TARIFFS) if "trace" in a else None
    new = _trace(b, window, orders.HUAXIN) if "trace" in b else None
    result = dict(
        supplemental=extra, stress=False, offset=0, in_paired_offsets=included,
        legacy_blocked=a.get("blocked"), personal_blocked=b.get("blocked"),
        same_fills=None, same_holdings=None, fixed_commission_saving=None,
    )
    if old:
        result.update(
            legacy_trades=len(old[0]), legacy_commission=old[2],
            fixed_personal_commission=old[3], fixed_commission_saving=old[2]-old[3],
        )
    if new:
        result.update(personal_trades=len(new[0]), personal_commission=new[2])
    if old and new:
        result.update(
            same_fills=old[0] == new[0], same_holdings=old[1] == new[1],
            identical_trades=len(set(old[0]) & set(new[0])),
        )
    return result


def _layer(legacy, personal, offsets, extra, stress):
    keys = [(extra, stress, i) for i in pairs.OFFSETS]
    differences, identical, same_final = {}, [], []
    for i in offsets:
        a, old = legacy[extra, stress, i]
        b, new = personal[extra, stress, i]
        diff = differences[i] = {
            k: new[k]-old[k] for k in old if new[k] is not None and old[k] is not None
        }
        if a["holdings_sha256"] == b["holdings_sha256"]:
            same_final.append(i)
        if a["execution_sha256"] == b["execution_sha256"]:
            if (
                i not in same_final or diff["trades"] or diff["net"] != -diff["commission"]
                or diff["friction"] != diff["commission"]
            ):
                raise ValueError("same executions with inconsistent net, fees or holdings")
            identical.append(i)
    deltas = list(differences.values())
    result = dict(
        supplemental=extra, stress=stress, offsets=offsets.copy(), paired=len(offsets),
        legacy_blocked=sum(legacy[k][1] is None for k in keys),
        personal_blocked=sum(personal[k][1] is None for k in keys),
        changed_trades=sum(v["trades"] != 0 for v in deltas),
        same_fills=len(identical), changed_fills=len(offsets)-len(identical),
        same_holdings=len(same_final), changed_holdings=len(offsets)-len(same_final),
        median_net_delta_same_fills=pairs._median([differences[i]["net"] for i in identical]),
        median_net_delta_changed_fills=pairs._median([
            differences[i]["net"] for i in offsets if i not in identical
        ]),
        sharpe_paired=sum("sharpe" in v for v in deltas),
        triple=sum(all(v.get(k, 0) > 0 for k in ("total", "drawdown", "sharpe")) for v in deltas),
    )
    for k in ("net", "commission", "fees", "friction", "trades", "turnover",
              "total", "drawdown", "sharpe"):
        diffs = [v[k] for v in deltas if k in v]
        result[f"median_{k}_delta"] = pairs._median(diffs)
        if k in ("total", "drawdown", "sharpe"):
            result[f"better_{k}"] = sum(x > 0 for x in diffs)
    return result


def _window(w, window, legacy, personal):
    layers, traces = [], []
    for extra in pairs.FLAGS:
        offsets = [
            i for i in pairs.OFFSETS if all(
                side[extra, stress, i][1] is not None
                for side in (legacy, personal) for stress in pairs.FLAGS
            )
        ]
        for stress in pairs.FLAGS:
            layers.append(_layer(legacy, personal, offsets, extra, stress))
        if w in (0, 6):
            key = extra, False, 0
            traces.append(_zero(window, legacy[key][0], personal[key][0], extra, 0 in offsets))
    return dict(
        window=w, start=window["start"], end=window["end"], sessions=window["sessions"],
        by_settlement=layers, trace_zero=traces,
    )


def compare(legacy, personal, name, interval=60):
    """Compare two authenticated, JSON-decoded originals. No rights sidecars.

    Match both stress scenarios under both tariffs within each settlement.
    Each median is taken over per-offset differences, never unrelated medians.
    The offset-zero diagnostic has its own coverage and never fills a missing row.
    """
    try:
        rules, changed = _identity(legacy, personal, name, interval)
        with localcontext(Context(prec=256)) as ctx:
            ctx.traps[Inexact] = True
            left, right = (_scan(r, name, interval) for r in (legacy, personal))
            windows = [legacy["continuous"], *legacy["windows"]]
            records = [
                _window(w, window, a, b)
                for w, (window, a, b) in enumerate(zip(windows, left, right, strict=True))
            ]
    except (DecimalException, KeyError, TypeError, IndexError, AttributeError) as exc:
        raise ValueError("incomplete or inexact mixed-account cost comparison") from exc
    return dict(
        version=VERSION, source_version=SOURCE, plan=PLAN, name=name, interval=interval,
        research_only=True, ex_post=True, automatic_promotion=False, planned=len(pairs.OFFSETS),
        legacy_fees_sha256=report.FEES, personal_fees_sha256=report.PERSONAL_FEES,
        rules_sha256=rules, clock_sha256=report.CLOCK, different_universe_batches=changed,
        continuous=records[0], windows=records[1:],
    )
