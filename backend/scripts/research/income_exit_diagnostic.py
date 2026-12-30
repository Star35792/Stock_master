"""Paired, retrospective diagnosis of annual-report exits. Never a trading policy."""

import json
from collections import Counter, defaultdict
from decimal import Context, Decimal, localcontext
from hashlib import sha256
from pathlib import Path
from statistics import median

from scripts.research import (
    income_materiality as rules,
    income_report as report,
    income_study as income,
)

PLAN = "20261229-2108-income-exit-diagnostic-plan"
PLAN_SHA = "99161d7ffcf339488c54b2ab3b563c52f9a24375a3a82e9dac253c8087c48c93"
FILING = ("20261229-1957", "29e0e4264647184648d8686b2d29c34ef8b2e304f04f0bfe109ffedbb7eefac8")
EXITS = income.filings.exits
CONTROLS = {"H": income.HOLD, "OS": EXITS.ORDINARY, "OP": EXITS.ORDINARY_CONTROL}
STUDY = income.audit.study
METRICS = (
    "total",
    "cagr",
    "drawdown",
    "sharpe",
    "turnover",
    "friction",
    "tax",
    "trades",
    "stock_exposure",
    "stock_gross",
    "final",
)


def _reference():
    plan = Path(__file__).resolve().parents[3] / "aiDoc" / "research" / f"{PLAN}.md"
    if sha256(plan.read_text(encoding="utf8").encode()).hexdigest() != PLAN_SHA:
        raise ValueError("changed exit diagnostic plan")
    receipt = income.read(*FILING, income.FILINGS)
    periods = income.periods(report.restore(receipt))
    references = []
    for period, base, new in zip(
        periods, income.source()["paths"], receipt["periods"], strict=True
    ):
        references.append(
            {
                (row["name"], row["stress"], row["offset"]): (row, seal)
                for row, seal in zip(period["accounts"], base + new["paths"], strict=True)
                if row["interval"] == 60
                and not row["supplemental"]
                and row["name"] in CONTROLS.values()
            }
        )
    if len(references) != 7 or any(len(index) != 120 for index in references):
        raise ValueError("incomplete pairs in reference")
    return references, receipt["signals"]


def _accounts(history, ordinary, continuous, amendments):
    variants = rules.VARIANTS if continuous else rules.VARIANTS[:3]
    arms = tuple(amendments) if amendments else variants
    books = {}
    for label in (*CONTROLS, *arms):
        name = CONTROLS.get(label, amendments.get(label, EXITS.ORDINARY))
        observations = defaultdict(dict)
        for key in STUDY.settings((name,)):
            if key.supplemental or key.interval != 60:
                continue
            book = income.Book(key, history.funds, observations=observations, design=income.FILINGS)
            if label in variants:
                book.active = rules.policy(label, ordinary)
            books[label, key.stress, key.offset] = book
    return books


def _collect(books, days, reference):
    result = {}
    for key, book in books.items():
        label, stress, offset = key
        row = book.outcome(days)
        note = book.observations[str(days[0]), str(days[-1])][book.setup]
        if label in CONTROLS:
            original, seal = reference[CONTROLS[label], stress, offset]
            data = income.encoded(row)
            data["observation"] = income.encoded(note)
            if seal != [row["closes"], row["path_sha256"]] or any(
                k not in data or data[k] != v for k, v in original.items() if k != "trace"
            ):
                raise ValueError(f"account does not match sealed reference {key}")
        fields = (
            ("blocked", "completed_closes")
            if "blocked" in row
            else (
                *METRICS,
                "pending",
                "execution_sha256",
                "fills_sha256",
                "holdings_sha256",
            )
        )
        entry = {f: row[f] for f in fields}
        if "blocked" not in row:
            entry.update(
                activity=dict(
                    signals=row["journal"]["exits"],
                    orders=book.log,
                    fills=book.fills,
                    rejected=note["rejected"],
                    pending=note["pending"],
                ),
                sales=row["audit"].get("exit_fills", 0),
                rejects=sum(v for k, v in row["audit"].items() if k.startswith("reject_")),
                missing_prior=row["audit"].get("missing_second_prior", 0),
                exits=[
                    (e["symbol"], e["evidence"]["year"], e["signal"], e["filled"])
                    for e in row["journal"]["exits"]
                ],
            )
        result[key] = dict(entry, path=row["path_sha256"], closes=row["closes"])
    return result


def replay(prepared, panels, *, reported=None, profiles=None):
    """Rerun one study at a time. Export paths only after matching all archived controls."""
    if income.lake_market._active.get() != income.SNAPSHOT:
        raise ValueError("wrong research snapshot")
    STUDY.verify_plan()
    reference, signals = _reference()
    history, menus, *_ = prepared
    history.verify_derived()
    days = history.days[-STUDY.venue.SAMPLE :]
    if income.audit.base.digest(income._panel(days, history, menus)) != income.audit.base.PANEL:
        raise ValueError("unexpected stock panel")
    joint, proof = income.filings.combine(menus, *panels)
    if proof != signals or list(joint) != days or income.Book.tariffs != STUDY.orders.HUAXIN:
        raise ValueError("unexpected annual inputs or costs")
    amendments = {}
    observed = None
    if reported is not None:
        from scripts.research.income_reported_exits import ARMS, project

        amendments = ARMS
        observed, _ = project(joint, panels[0], reported)
    coverage_arms = ("OS", "OP", *amendments)
    issuer = STUDY.distribution.load_distribution()
    if issuer.sha256 != STUDY.PRICE_PROOF:
        raise ValueError("changed distribution evidence")
    permanent = _accounts(history, panels[0], True, amendments)
    rolling = {}
    periods, i = [], 0
    coverage = Counter()

    def required():
        return set().union(*(b.required() for g in (permanent, rolling) for b in g.values()))

    for batch in STUDY.venue.batches(
        history,
        required,
        start=days[0],
        distribution=issuer,
        extra_stocks=joint,
    ):
        for day in batch.days:
            if day != days[i]:
                raise ValueError("unaligned calendar")
            if i % STUDY.BLOCK == 0:
                rolling = _accounts(history, panels[0], False, amendments)
            market = batch.day(day)
            current = dict.fromkeys(CONTROLS.values(), STUDY._eligible(market, joint[day]))
            amended = dict.fromkeys(amendments.values(), observed[day]) if amendments else {}
            for group in (permanent, rolling):
                for (label, stress, _), book in group.items():
                    watch = group is permanent and not stress and label in coverage_arms
                    if watch:
                        before = book.audit.get("filing_comparable", 0)
                    book.step(market, amended if label in amendments else current)
                    if watch:
                        coverage[label, day.year] += book.audit.get("filing_comparable", 0) - before
            i += 1
            if i % STUDY.BLOCK == 0:
                periods.append(
                    _collect(rolling, days[i - STUDY.BLOCK : i], reference[len(periods) + 1])
                )
                print("diagnostic days", i, flush=True)
                rolling = {}
    if i != len(days) or len(periods) != 6 or issuer != STUDY.distribution.load_distribution():
        raise ValueError("incomplete diagnostic replay")
    history.verify()
    income.filings.verify(joint, proof)
    periods.insert(0, _collect(permanent, days, reference[0]))
    if profiles is not None:
        if profiles:
            raise ValueError("profiles must start empty")
        for (arm, stress, offset), book in permanent.items():
            if not stress and "blocked" not in periods[0][arm, stress, offset]:
                profiles[arm, offset] = dict(
                    equity=tuple(book.equity),
                    stocks=tuple(book.invested),
                    fills=tuple(book.fills),
                    holdings=tuple(sorted(book.holdings)),
                )
    for arm in coverage_arms:
        measured = sum(
            b.audit["filing_comparable"]
            for (a, stress, _), b in permanent.items()
            if a == arm and not stress
        )
        if measured != sum(v for (name, _), v in coverage.items() if name == arm):
            raise ValueError("inconsistent annual comparisons")
    return periods, {
        name: {str(y): v for (a, y), v in coverage.items() if a == name} for name in coverage_arms
    }


def compare(rows, label, control):
    """Only the same offsets, complete under both tariffs, contribute to the test."""
    valid = []
    for offset in STUDY.pairs.OFFSETS:
        four = [rows[name, stress, offset] for name in (label, control) for stress in (False, True)]
        if all("blocked" not in r and all(r[k] is not None for k in METRICS) for r in four):
            valid.append(offset)
    if not valid:
        return dict(n=0, joint=[], passed=False, layers=[])
    joint, layers = set(valid), []
    passed = len(valid) >= 18
    for stress in (False, True):
        one, old = ([rows[name, stress, i] for i in valid] for name in (label, control))
        differences = [
            {k: Decimal(a[k]) - Decimal(b[k]) for k in METRICS}
            for a, b in zip(one, old, strict=True)
        ]

        def centres(values):
            return {k: median(Decimal(row[k]) for row in values) for k in METRICS}

        delta = centres(differences)
        joint &= {
            i
            for i, row in zip(valid, differences, strict=True)
            if all(row[k] > 0 for k in ("total", "drawdown", "sharpe"))
        }
        worst, prior = (min(Decimal(a["drawdown"]) for a in group) for group in (one, old))
        passed &= all(delta[k] > 0 for k in METRICS[:4]) and worst >= prior
        changed = [
            i
            for i, a, b in zip(valid, one, old, strict=True)
            if a["execution_sha256"] != b["execution_sha256"]
        ]
        moved = [r for i, r in zip(valid, differences, strict=True) if i in changed]
        layers.append(
            dict(
                metrics=centres(one),
                delta=delta,
                stress=stress,
                worst=worst,
                prior_worst=prior,
                changes=changed,
                changed_delta=centres(moved) if moved else None,
                increased=sum(r["total"] > 0 for r in differences),
                decreased=sum(r["total"] < 0 for r in differences),
                trades=sum(r["trades"] for r in one),
                sales=sum(r["sales"] for r in one),
                missing_prior=sum(r["missing_prior"] for r in one),
            )
        )
    return dict(
        n=len(valid), joint=sorted(joint), passed=passed and len(joint) >= 11, layers=layers
    )


def _joint_passed(tests, arm):
    common = [
        a["passed"] and b["passed"]
        for a, b in zip(tests[arm + "-OS"], tests[arm + "-H"], strict=True)
    ]
    return len(common) == 7 and common[0] and sum(common[1:]) >= 4


def summarize(periods, coverage, *, reported=None):
    if len(periods) != 7:
        raise ValueError("missing experiment period")
    targets, references, plan = rules.VARIANTS[:3], ("OS", "H"), PLAN
    if reported is not None:
        from scripts.research.income_reported_exits import PLAN as source_plan

        targets, references, plan = ("OSR", "OPR"), ("OS", "OP", "H", "OPR"), source_plan
    tests = {}
    for i, rows in enumerate(periods):
        labels = (*CONTROLS, *(targets if i or reported is not None else rules.VARIANTS))
        if set(rows) != {
            (a, s, o) for a in labels for s in (False, True) for o in STUDY.pairs.OFFSETS
        }:
            raise ValueError("incomplete diagnostic grid")
        for arm in labels:
            for control in references:
                if arm != control:
                    tests.setdefault(arm + "-" + control, []).append(compare(rows, arm, control))
    return dict(
        plan=plan,
        research_only=True,
        automatic_promotion=False,
        ex_post=True,
        pit_verified=False,
        calendar="2021-01-18/2026-12-25",
        filings=FILING[1],
        coverage=coverage,
        paths=[
            income.digest(
                income.encoded(
                    [
                        (key, {k: v for k, v in r.items() if k != "activity"})
                        for key, r in sorted(period.items())
                    ]
                )
            )
            for period in periods
        ],
        blocks=[[(k, row["blocked"]) for k, row in p.items() if "blocked" in row] for p in periods],
        tests=tests,
        reported=reported,
        events=[
            [(key, r["activity"]) for key, r in sorted(p.items()) if "blocked" not in r]
            for p in periods
        ],
        passed={
            arm: _joint_passed(tests, arm)
            for arm in (("OSR",) if reported is not None else targets)
        },
    )


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reported", action="store_true", help="Study the same edition's comparative column only"
    )
    parser.add_argument(
        "--benchmark", action="store_true", help="Post-run style review on the frozen paths"
    )
    options = parser.parse_args()
    with localcontext(Context(prec=28)):
        with income.lake_market.snapshot() as snapshot:
            if snapshot != income.SNAPSHOT:
                raise ValueError("wrong research snapshot")
            prepared = income.audit.inputs()
        panels = income.filings.inputs(prepared[1])
        pairs = notes = None
        if options.reported:
            from scripts.research import income_reported_exits as amended

            pairs = amended.load(panels[0])
            joint, _ = income.filings.combine(prepared[1], *panels)
            _, notes = amended.project(joint, panels[0], pairs)
        profiles = {} if options.benchmark else None
        with income.lake_market.snapshot():
            records = replay(prepared, panels, reported=pairs, profiles=profiles)
        result = summarize(*records, reported=notes)
        if profiles is not None:
            from scripts.research import income_style_review

            result["benchmark"] = income_style_review.review(tuple(prepared[1]), profiles)
        print(json.dumps(result, default=str, sort_keys=True, ensure_ascii=False))


if __name__ == "__main__":
    main()
