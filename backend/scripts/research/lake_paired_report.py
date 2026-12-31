"""Predeclared paired comparisons. Only matched offsets count; every failure stays visible."""

import argparse
import gzip
import json
import re
from collections import Counter
from decimal import Decimal as D, localcontext
from hashlib import sha256
from itertools import product
from statistics import median

from scripts.research import lake_pure_policy as policy

BASE = "inc_stocks"
H = "exit_daily"
METRICS = ("total", "cagr", "drawdown", "sharpe", "turnover", "friction")
PRIMARY = ("total", "drawdown", "sharpe")
SCENARIOS = tuple(product((False, True), repeat=2))


def filtered(rows, name, interval, supplemental, stress):
    group = [
        r
        for r in rows
        if (r["name"], r["interval"], r["supplemental"], r["stress"])
        == (name, interval, supplemental, stress)
    ]
    if len(group) != 20 or {r["offset"] for r in group} != set(range(0, 60, 3)):
        raise ValueError("incomplete offset grid")
    ok = {r["offset"]: r for r in group if "blocked" not in r}
    failed = Counter(r["blocked"] for r in group if "blocked" in r)
    return ok, failed


def med(rows):
    return {
        k: median(vals) if (vals := [D(x[k]) for x in rows if x[k] is not None]) else None
        for k in METRICS
    }


def positive(changes):
    return all(changes[k] is not None and changes[k] > 0 for k in PRIMARY)


def layer(rows, arm, reference, interval, supplemental, stress):
    a, fa = filtered(rows, arm, interval, supplemental, stress)
    b, fb = filtered(rows, reference, interval, supplemental, stress)
    # Match the same starts under both fee schedules for this settlement regime.
    other_a, _ = filtered(rows, arm, interval, supplemental, not stress)
    other_b, _ = filtered(rows, reference, interval, supplemental, not stress)
    paired = sorted(a.keys() & b.keys() & other_a.keys() & other_b.keys())
    differences = {
        i: {
            k: D(a[i][k]) - D(b[i][k]) if a[i][k] is not None and b[i][k] is not None else None
            for k in METRICS
        }
        for i in paired
    }
    improved = sorted(i for i, v in differences.items() if positive(v))
    delta = med(differences.values())
    worst = min((D(x["drawdown"]) for x in a.values()), default=None)
    anchor = min((D(x["drawdown"]) for x in b.values()), default=None)
    paired_worst = min((D(a[i]["drawdown"]) for i in paired), default=None)
    paired_anchor = min((D(b[i]["drawdown"]) for i in paired), default=None)
    passed = (
        positive(delta)
        and paired_anchor is not None
        and paired_worst is not None
        and paired_worst >= paired_anchor
        and len(a) >= len(b)
        and len(improved) >= 11
    )
    return dict(
        supplemental=supplemental,
        stress=stress,
        complete=len(a),
        control_complete=len(b),
        paired=len(paired),
        improved=improved,
        failures=fa,
        control_failures=fb,
        level=med(a.values()),
        control=med(b.values()),
        delta=delta,
        worst=worst,
        control_worst=anchor,
        paired_worst=paired_worst,
        paired_control_worst=paired_anchor,
        matched_offsets=paired,
        passed=passed,
        offset_delta=differences,
    )


def period(section, arm, ref, interval):
    cases = [layer(section["accounts"], arm, ref, interval, *opts) for opts in SCENARIOS]
    same = sorted(set.intersection(*(set(row["improved"]) for row in cases)))
    return dict(
        start=section["start"],
        end=section["end"],
        cases=cases,
        same=same,
        passed=len(same) >= 11 and all(r["passed"] for r in cases),
    )


def contrast(result, arm, ref, interval):
    long = period(result["continuous"], arm, ref, interval)
    spans = [period(section, arm, ref, interval) for section in result["windows"]]
    if len(spans) != 6:
        raise ValueError("six reset windows required")
    wins = [i + 1 for i, window in enumerate(spans) if window["passed"]]
    loo = []
    for j in range(4):
        values = [window["cases"][j]["delta"]["total"] for window in spans]
        loo.append(None if None in values else min((sum(values) - v) / 5 for v in values))
    passed = long["passed"] and len(wins) >= 4 and all(x is not None and x > 0 for x in loo)
    return dict(
        arm=arm,
        reference=ref,
        interval=interval,
        continuous=long,
        windows=spans,
        stable=wins,
        leave_one_out_floor=loo,
        passed=passed,
    )


def summarize(trial):
    result = trial["result"]
    if (
        trial["plan"] != policy.PLAN
        or trial["policy"] != policy.VERSION
        or tuple(result["names"]) != policy.NAMES
        or not result["research_only"]
        or result["pit_verified"]
        or result["tradability_verified"]
        or result["survivorship_bias_resolved"]
        or trial["automatic_promotion"]
    ):
        raise ValueError("changed trial or evidence status")
    with localcontext(prec=128):
        contrasts = [
            contrast(result, arm, ref, i)
            for i in (60, 20)
            for arm in (H, policy.HOLD, policy.SELECT)
            for ref in (BASE, H)
            if arm != ref
        ]
    joint = all(c["passed"] for c in contrasts if c["interval"] == 60 and c["arm"] != H)
    return dict(
        plan=trial["plan"],
        snapshot=trial["snapshot"],
        version="paired_common_costs_v2",
        research_only=True,
        automatic_promotion=False,
        joint_authorized=joint,
        comparisons=contrasts,
    )


FROZEN = "20261229-0811"
TRIAL_HASH = "e077d67f0a3d56cf4909bc12f267b2749d2d524c733d2b05775cbf20342ffc93"
CONTROL_HASH = "abe254f154d7092ff6d5a526dfe9fe400cf3047f20a5709bf4c5364e75b50530"
SOURCE_HASH = "3ca273f55eabfd2be0f4624b682abbb75dc10b0f7ab1ab06c73fb2320d4161b4"


def read_archive(stamp, kind, expected):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{4}", stamp) or kind not in ("trial", "source", "control"):
        raise ValueError("invalid archive identifier")
    blob = (policy.audit.FOLDER / f"{stamp}-lake-{kind}.json.gz").read_bytes()
    digest = sha256(blob).hexdigest()
    if digest != expected:
        raise ValueError(f"{kind} receipt mismatch")
    return json.loads(gzip.decompress(blob))


def verify_archive(stamp, source=None, expected=None, control_hash=None):
    """Recheck all three files before allowing standalone interpretation of results."""
    if stamp == FROZEN:
        source, expected, control_hash = "20261229-0703", TRIAL_HASH, CONTROL_HASH
    if not all((source, expected, control_hash)):
        raise ValueError("new runs require source timestamp, trial and control SHA-256")
    trial = read_archive(stamp, "trial", expected)
    control = read_archive(stamp, "control", control_hash)
    source_hash = SOURCE_HASH if stamp == FROZEN else trial["source_sha256"]
    original = read_archive(source, "source", source_hash)
    if (
        trial["snapshot"] != control["snapshot"]
        or (stamp == FROZEN and trial["snapshot"] != 131)
        or control["source_sha256"] != source_hash
        or trial["source_sha256"] != source_hash
        or policy.audit.check(original, control) != control["closes"]
        or trial["proof"] != control["proof"]
        or len(control["paths"]) != 7
    ):
        raise ValueError("incoherent control chain")
    for a, b in zip(control["paths"], trial["paths"], strict=True):
        if len(a) != 480 or len(b) != 800 or b[: len(a)] != a:
            raise ValueError("trial no longer reproduces controls")
    for key in ("data", "rules", "issuer", "offsets", "intervals", "capital", "costs"):
        if trial["result"][key] != control["result"][key]:
            raise ValueError("trial input drift: " + key)
    proof = policy.audit.base.verify_paths(trial["result"], control["result"], policy.audit.CONTROL)
    if proof != control["proof"]:
        raise ValueError("unverified original paths")
    report = summarize(trial)
    report.update(source_sha256=source_hash, control_sha256=control_hash, trial_sha256=expected)
    return policy.audit.base.encoded(report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("timestamp")
    parser.add_argument("--source")
    parser.add_argument("--trial-sha256")
    parser.add_argument("--control-sha256")
    parser.add_argument("--store", action="store_true", help="create a new pairs-v2 archive")
    args = parser.parse_args()
    result = verify_archive(args.timestamp, args.source, args.trial_sha256, args.control_sha256)
    for row in result["comparisons"]:
        detail = row["continuous"]
        print(
            row["interval"],
            row["arm"],
            row["reference"],
            len(detail["same"]),
            row["stable"],
            row["passed"],
            detail["cases"][0]["delta"],
        )
    print("joint", result["joint_authorized"])
    if args.store:
        policy.audit.archive(args.timestamp, "pairs-v2", result)
