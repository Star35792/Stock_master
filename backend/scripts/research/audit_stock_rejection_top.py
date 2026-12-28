"""Post-selection gross returns of frozen equal-weight rejection targets. Research only."""

import argparse
import json
from collections import Counter, defaultdict
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from random import Random
from statistics import mean, median

import duckdb

from scripts.research import (
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)

NAMES = ("plain", "omit_volume_stability_20")
SIZE = 20
ARCHIVE = "ce9a59fd3c26af2153d96bcec68c801bd8a9909a886e96010053a7d411951aa4"


def freeze_targets(scores, paths, windows, info, archive):
    if archive["targets_sha256"] != {k: replay.digest(p.signals) for k, p in paths.items()}:
        raise ValueError("original targets or exits changed")
    blocks = {
        day: window.days[0] for window, row in zip(windows, info, strict=True)
        if study.rejected(row) for day in window.dates
    }
    expected = [(r["day"], r["eligible"]) for r in archive["score_diagnostics"]["days"]]
    if list(blocks) != list(scores) or expected != [
        (str(d), len(v["plain"])) for d, v in scores.items()
    ]:
        raise ValueError("changed rejection grid or coverage")
    frozen = []
    for day, variants in scores.items():
        pool = set(variants["plain"])
        ranks = []
        for name in NAMES:
            values = variants[name]
            if pool != values.keys() or len(values) < SIZE:
                raise ValueError("unequal ranking pools")
            ranked = sorted(values, key=lambda s: (-values[s], s))
            picks = [s for s in paths[name].signals if s.signal_date == day and s.target_weight > 0]
            if (
                len(picks) != SIZE or set(ranked[:SIZE]) != {s.symbol for s in picks}
                or any(s.target_weight != study.SCALE / SIZE for s in picks)
            ):
                raise ValueError("changed top ranks or nominal weights")
            ranks.append({s: i for i, s in enumerate(ranked, 1)})
        frozen.append((day, blocks[day], pool, ranks))
    return frozen


def states(con, sessions):
    return con.execute("""
        WITH daily AS NOT MATERIALIZED (
            SELECT symbol,trade_date,status,source_name,batch_id
            FROM control.market.security_status_event WHERE trade_date BETWEEN ? AND ?
        )
        SELECT * FROM daily SEMI JOIN (
            SELECT symbol,trade_date FROM daily WHERE status IN ('suspended','delisted')
        ) USING (symbol,trade_date)
        ORDER BY ALL
    """, [sessions[0], sessions[-1]]).fetchall()


def label_returns(con, span, pool, flags):
    """One contiguous T through T+21 segment. Labels have no effect on the signal list."""
    if len(span) != 22 or span != sorted(set(span)):
        raise ValueError("invalid forward calendar")
    rows = con.execute("""
        SELECT a.symbol,a.segment,b.adjusted_open,z.adjusted_open,z.segment
        FROM label_bars a
        LEFT JOIN label_bars b ON a.symbol=b.symbol AND b.seq=a.seq+1 AND b.trade_date=?
        LEFT JOIN label_bars z ON a.symbol=z.symbol AND z.seq=a.seq+21 AND z.trade_date=?
        WHERE a.trade_date=? AND a.symbol IN (SELECT unnest(?)) ORDER BY a.symbol
    """, [span[1], span[-1], span[0], sorted(pool)]).fetchall()
    if len(rows) != len(pool) or {r[0] for r in rows} != pool:
        raise ValueError("ambiguous or missing signal-day observations")
    returns, gaps, issues = {}, set(), {}
    flagged = {s for d in span for s in flags.get(d, {})}
    for symbol, segment, first, last, end in rows:
        if segment is None:
            raise ValueError("missing segment id")
        if segment != end:
            gaps.add(symbol)
            continue
        if not all(isinstance(x, Decimal) and x.is_finite() and x > 0 for x in (first, last)):
            raise ValueError("invalid adjusted open")
        if symbol in flagged:
            issues[symbol] = "state_conflict"
        else:
            returns[symbol] = last / first - 1
    if gaps:
        first_missing = con.execute("""
            WITH lost AS (
                SELECT g.symbol,min(t.trade_date) AS missing
                FROM (SELECT unnest(?) AS symbol) g CROSS JOIN sessions t
                ANTI JOIN label_bars a ON g.symbol=a.symbol AND t.trade_date=a.trade_date
                WHERE t.trade_date BETWEEN ? AND ?
                GROUP BY g.symbol
            )
            SELECT l.symbol,l.missing,
                   EXISTS (SELECT 1 FROM invalid_events i
                           WHERE i.symbol=l.symbol AND i.ex_date=l.missing)
            FROM lost l ORDER BY l.symbol
        """, [sorted(gaps), span[1], span[-1]]).fetchall()
        if {s for s, _, _ in first_missing} != gaps:
            raise ValueError("unexplained label discontinuity")
        for s, missing, invalid in first_missing:
            codes = flags.get(missing, {}).get(s, [])
            if invalid:
                reason = "invalid_action"
            elif len(codes) == 1 and codes[0] in ("suspended", "delisted"):
                reason = codes[0]
            else:
                reason = "state_conflict" if codes else "other_gap"
            issues[s] = reason
    if not returns or returns.keys() | issues.keys() != pool or returns.keys() & issues.keys():
        raise ValueError("incomplete post-selection accounting")
    return returns, issues


def contrast(left, right, values, issues):
    """Do not redistribute a missing name's weight among the surviving names."""
    if (
        len(left) != SIZE or len(right) != SIZE
        or not (left | right) <= values.keys() | issues.keys()
        or values.keys() & issues.keys()
    ):
        raise ValueError("invalid paired coverage")
    common, a, b = left & right, left - right, right - left
    known = sum((values[s] for s in sorted(b) if s in values), Decimal()) - sum(
        (values[s] for s in sorted(a) if s in values), Decimal()
    )
    missing = {k: Counter(issues[s] for s in sorted(group) if s in issues)
               for k, group in (("common", common), ("plain_only", a), ("omit_only", b))}
    gap = bool(missing["plain_only"] or missing["omit_only"])
    pool_mean = mean(list(values.values()))
    row = dict(
        observed=len(values), pool_mean=pool_mean, reasons=Counter(issues.values()),
        missing=missing, known_contribution=known/SIZE,
        offsetting_unknown_sum=-known if gap else None,
        exclusive_delta=None if gap else known/SIZE,
        complete_delta=None, labels_sha256=replay.digest([values, issues]),
    )
    if not gap and not missing["common"]:
        base = mean([values[s] for s in sorted(left)])
        alternative = mean([values[s] for s in sorted(right)])
        row.update(
            complete_delta=known/SIZE, plain=base, omit=alternative,
            plain_excess=base-pool_mean, omit_excess=alternative-pool_mean,
        )
    return row


def diagnose(con, frozen, sessions, flags):
    rows = []
    for day, block, pool, ranks in frozen:
        i = sessions.index(day)
        left, right = [{s for s, rank in r.items() if rank <= SIZE} for r in ranks]
        row = dict(
            day=day, block=block, eligible=len(pool), overlap=len(left & right),
            ranks_sha256=replay.digest(ranks),
            omitted_ranks=sorted(ranks[1][s] for s in left-right),
            promoted_ranks=sorted(ranks[0][s] for s in right-left),
            entry=None, end=None,
        )
        if i+21 < len(sessions):
            span = sessions[i:i+22]
            values, issues = label_returns(con, span, pool, flags)
            row.update(
                entry=span[1], end=span[-1], **contrast(left, right, values, issues),
            )
        rows.append(row)
    return rows


def paired_dates(periods, field):
    """Resample whole rejected refits within each period. Weight by the valid day count."""
    groups, dates = [], []
    for rows in periods:
        blocks = defaultdict(list)
        for row in rows:
            group = blocks[row["block"]]
            if row.get(field) is not None:
                group.append(row[field])
                dates.append(row[field])
        groups.append([(sum(v, Decimal()), len(v)) for v in blocks.values()])
    count = len(dates)
    usable = sum(n > 0 for group in groups for _, n in group)
    report = dict(
        days=count, wins=sum(v > 0 for v in dates), ties=dates.count(0),
        average=mean(dates) if count else None, median=median(dates) if count else None,
        without_best_three=mean(sorted(dates)[:-3]) if count > 3 else None,
        blocks=sum(map(len, groups)), usable_blocks=usable, draws=0, empty=0,
        low=None, high=None,
    )
    if usable < 2 or all(sum(n > 0 for _, n in g) < 2 for g in groups):
        return report
    samples = []
    rng = Random(study.SEED)
    for _ in range(study.DRAWS):
        picks = [rng.choice(group) for group in groups for _ in group]
        n = sum(v[1] for v in picks)
        if n:
            samples.append(sum(v[0] for v in picks) / n)
    samples.sort()
    n = len(samples)
    report.update(draws=study.DRAWS, empty=study.DRAWS-n)
    if n:
        report.update(low=samples[(n-1)//40], high=samples[(39*n-1)//40])
    return report


def summarize(periods):
    if not periods or any(
        not rows or [r["day"] for r in rows] != sorted({r["day"] for r in rows})
        for rows in periods
    ):
        raise ValueError("empty or duplicated rejection calendar")
    complete = [r for rows in periods for r in rows if r.get("complete_delta") is not None]
    return dict(
        signals=sum(map(len, periods)),
        mature=sum(r["end"] is not None for rows in periods for r in rows),
        complete=paired_dates(periods, "complete_delta"),
        exclusive=paired_dates(periods, "exclusive_delta"),
        levels={
            field: mean([r[field] for r in complete]) if complete else None
            for field in ("plain", "omit", "plain_excess", "omit_excess", "pool_mean")
        },
    )


def compare(con, store, period, original):
    control, config, candidates, days, policy, evidence, _ = ref.prepare_panel(
        con, store, period, selection_policy="training_ic_v2", include_label_bars=True,
    )
    sessions = days[ref.TRAIN:]
    if (
        (config["top_n"], config["rebalance_interval"], config["signal_lag"]) != (SIZE, 20, 1)
        or control != original["control_sha256"]
        or original["sessions_sha256"] != replay.digest(days)
        or original["policy"] != json.loads(json.dumps(policy.to_snapshot(), default=str))
        or original["evidence_sha256"] != replay.digest({
            k: list(v.items()) for k, v in evidence.items()
        })
    ):
        raise ValueError("wrong ablation archive or inputs")
    windows, info, _ = ref.make_paths(
        con, days, config, candidates, evidence, policy, "reduced30",
    )
    paths, scores = study.factor_paths(con, windows, info)
    frozen = freeze_targets(scores, paths, windows, info, original)
    flags = defaultdict(lambda: defaultdict(list))
    statuses = states(con, sessions)
    for symbol, day, code, source, batch in statuses:
        valid = (source or "").strip() and batch and batch > 0
        flags[day][symbol].append(code if valid else "unknown")
    rows = diagnose(con, frozen, sessions, flags)
    if (
        control != replay.control_digest(con, period.history, period.end)
        or statuses != states(con, sessions)
    ):
        raise ValueError("post-selection controls changed")
    return dict(
        control_sha256=control, status_sha256=replay.digest(statuses),
        targets_sha256=original["targets_sha256"], results=rows, summary=summarize([rows]),
    )


def run(archive_bytes, periods=study.PERIODS):
    if sha256(archive_bytes).hexdigest() != ARCHIVE:
        raise ValueError("wrong archived factor comparison")
    archive = json.loads(archive_bytes)
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    if archive["market_sha256"] != replay.digest(files) or archive["release"] != ref.RELEASE:
        raise ValueError("market archive drift")
    results = {}
    for label in periods:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con:
            results[label] = compare(con, store, ref.PERIODS[label], archive["periods"][label])
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm inputs changed")
    summary = summarize([p["results"] for p in results.values()])
    if tuple(periods) == study.PERIODS and summary["signals"] != 51:
        raise ValueError("wrong number of rejection dates")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, release=ref.RELEASE, seed_contract_run=94,
        factor_version=ref.VERSION, archive_sha256=ARCHIVE, market_sha256=replay.digest(files),
        label="adjusted_open_1_to_21_contiguous", names=NAMES, size=SIZE, seed=study.SEED,
        periods=results, summary=summary,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--factors", type=Path, required=True)
    parser.add_argument("--period", choices=study.PERIODS)
    args = parser.parse_args()
    result = run(
        args.factors.read_bytes(), [args.period] if args.period else study.PERIODS,
    )
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
