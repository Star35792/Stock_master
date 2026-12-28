"""Frozen main-board trend, rank persistence and dated industry round-robin comparison."""

import json
from collections import Counter
from decimal import Decimal as D

from scripts.research import (
    freeze_main_board as ranks,
    main_board_variants as experiment,
    match_main_board_starts as paired,
    replay_dynamic_stock_pool as replay,
)

ARMS = ("trend", "industry", "persistent", "both")
WINDOW = 20


def industries(con, tape, current):
    """Match every candidate to at most one effective row. Do not use a present-day fallback."""
    pairs = [(s, d) for d, items in tape for s, _ in items]
    labels = {d: {} for d, _ in tape}
    if not pairs:
        return labels
    symbols, days = zip(*pairs, strict=True)
    rows = con.execute("""
        WITH wanted AS (SELECT unnest(?) symbol, unnest(?) trade_date)
        SELECT w.symbol,w.trade_date,h.industry,h.source_name
        FROM wanted w LEFT JOIN control.market.security_industry_history h
          ON w.symbol=h.symbol AND h.effective_from<=w.trade_date
          AND (h.effective_to IS NULL OR w.trade_date<h.effective_to)
        ORDER BY w.trade_date,w.symbol
    """, [list(symbols), list(days)]).fetchall()
    if len(rows) != len(pairs):
        raise ValueError("overlapping industry histories")
    for s, d, value, source in rows:
        if s in labels[d] or current[d].get(s) != value:
            raise ValueError("inconsistent as-of industry")
        label = (value or "").strip()
        labels[d][s] = (
            label if label and label.casefold() != "unknown" and (source or "").strip() else None
        )
    return labels


def rank_counts(tape):
    """Trailing appearances, including today, with a full 20-session warmup."""
    history, counts, scores = [], Counter(), {}
    last = None
    for d, entries in tape:
        if last is not None and d <= last:
            raise ValueError("unordered factor calendar")
        last = d
        ranks.select(entries, ())
        positive = {s for s, flag in entries if flag == 1}
        history.append(positive)
        counts.update(positive)
        if len(history) > WINDOW:
            counts.subtract(history.pop(0))
        scores[d] = {s: counts[s] for s in positive} if len(history) == WINDOW else None
    return scores


def rotate(entries, prior, tags):
    plain = ranks.select(entries, prior)
    names = [s for s, _ in entries]
    if set(names) != set(tags):
        raise ValueError("incomplete industry map")
    if not all(tags.values()):
        return plain
    # A stable first pass over all 16 preserves the rank order inside the retained/new sets.
    priority = sorted(names, key=lambda s: s not in prior)
    rounds, seen = {}, Counter()
    for s in priority:
        target = tags[s]
        seen[target] += 1
        rounds[s] = seen[target]
    chosen = sorted(priority, key=rounds.__getitem__)[:ranks.SEATS]
    return tuple(sorted(chosen))


def tilt(weights, scores):
    if scores is None:
        return weights.copy()
    if not weights.keys() <= scores.keys() or any(
        v != D("0.125") or type(scores[s]) is not int or not 1 <= scores[s] <= WINDOW
        for s, v in weights.items()
    ) or len(weights) > 8:
        raise ValueError("invalid persistence comparison")
    adjusted = {}
    for s in weights:
        # Number below minus number above equals twice the centered average rank.
        balance = sum((scores[s] > scores[t]) - (scores[s] < scores[t]) for t in weights)
        adjusted[s] = weights[s] + D(balance)/128
    if (
        sum(adjusted.values(), D()) != sum(weights.values(), D())
        or any(not D(9) <= v*128 <= D(23) for v in adjusted.values())
    ):
        raise ValueError("persistence altered total exposure or exceeded the tilt bound")
    return adjusted


def schedules(tape, sectors, scores):
    baseline = ranks.schedules(tape, 60)
    memory, result = {}, {}
    for i, (day, entries) in enumerate(tape):
        chosen = rotate(entries, memory.get(i % 60, ()), sectors[day])
        memory[i % 60] = chosen
        control, other = baseline[day]["trend"], ranks.allocate(entries, chosen)["trend"]
        result[day] = dict(
            trend=control, industry=other, persistent=tilt(control, scores[day]),
            both=tilt(other, scores[day]),
        )
    return result


class Study:
    version = "main-board-rotation-persistence-v1"

    def __init__(self):
        self.history = []
        self.tags = {}
        self.audit = {}

    def accounts(self, catalog):
        return experiment.accounts(catalog, ARMS)

    def advance(self, con, market, facts, states, tape, days, prior):
        current = tape[prior:prior+len(days)]
        if [d for d, _ in current] != days:
            raise ValueError("factor calendar changed")
        tags = industries(con, current, market[0].industries)
        fresh = prior == 0 and bool(self.history)
        if fresh:
            if current != self.history[-len(days):] or any(
                self.tags[d] != tags[d] for d in days
            ):
                raise ValueError("recent replay diverged from continuous market")
            prefix = self.history[:-len(days)][1-WINDOW:]
            scores = rank_counts(prefix + current)
            selected = current
        else:
            if self.history != tape[:prior]:
                raise ValueError("missing earlier signal history")
            self.history.extend(current)
            self.tags.update(tags)
            scores = rank_counts(self.history)
            selected = self.history
        plans = schedules(selected, self.tags, scores)
        label = "recent" if fresh else "continuous"
        self.audit[label] = dict(
            sessions=len(selected),
            incomplete=sum(not all(self.tags[d].values()) for d, _ in selected),
            warmup=sum(scores[d] is None for d, _ in selected),
            tags_sha256=replay.digest([(d, self.tags[d]) for d, _ in selected]),
            scores_sha256=replay.digest([(d, scores[d]) for d, _ in selected]),
            plans_sha256=replay.digest(list(plans.items())),
            different={
                name: sum(p[name] != p["trend"] for p in plans.values()) for name in ARMS
            },
        )
        paired.advance(con, market, facts, states, {(60, 0): plans}, days, prior)

    def details(self, state):
        return {}

    def design(self):
        if (
            self.audit["continuous"]["warmup"] != WINDOW-1 or self.audit["recent"]["warmup"]
            or self.audit["recent"]["sessions"] != experiment.attribution.LENGTH
        ):
            raise ValueError("unverified trailing rank history")
        return self.audit


def run():
    return experiment.run(Study())


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
