"""Verify the first post-2026-12-25 fit. Never issue orders or retune a rejected model."""

import argparse
import json
from datetime import date, timedelta

import duckdb

from scripts.research import compare_stock_risk_filters as ref, replay_dynamic_stock_pool as replay
from scripts.research.dynamic_stock_universe import build_history, daily_ics
from scripts.research.stock_training_labels import SUITES, fit

CUTOFF = date(2026, 12, 25)
FIRST = date(2026, 12, 28)
FROZEN_AT = "2026-12-27T13:54:17+08:00"
RELEASE = "20261226-1755-delisted-daily-backfill"
MARKET = "1e9c1b2a1b9faf7ef1d70570bb06bdb94f4a7f8d25cf81c8cf1de2d6254f52fd"
FROZEN = {
    "plain": (
        "portfolio",
        120,
        "c0d18c92dd1170c823d81cd9c184f9a35abd6dc2444f36e776705799499c0fcf",
        "ef4ba618e816a8e616914488451c12c37deb45b0ee5f6b09608d2bc4fd266ce3",
    ),
    "long_group": (
        "stability",
        260,
        "95f5975a5d06742379455674f6e78d9c0c9bb1d2f64671e4a81943e88c3cd7d6",
        "e71e782184bc8511353a023ce4f3146b42f2254d800269308a26f4b7af05c425",
    ),
}


def check_fit(name, train, info):
    _, length, dates_hash, fit_hash = FROZEN[name]
    if (
        len(train) != length
        or train[-1] != CUTOFF
        or replay.digest(train) != dates_hash
        or info["fit_sha256"] != fit_hash
        or info["gate"] != "exit"
        or info["weights"]
    ):
        raise ValueError(f"frozen training drift for {name}")


def coverage(con):
    """Date-level readiness only. Never slide the observation period over missing data."""
    grids = []
    for exchange in ("SH", "SZ", "BJ"):
        rows = con.execute(
            """
            SELECT trade_date FROM market.trading_calendar
            WHERE exchange=? AND is_open AND trade_date>? ORDER BY 1 LIMIT 60
        """,
            [exchange, CUTOFF],
        ).fetchall()
        days = [r[0] for r in rows]
        if days != sorted(set(days)) or (days and days[0] != FIRST):
            raise ValueError("changed forward calendar anchor or duplicate session")
        grids.append(days)
    days = grids[0]
    if any(g != days for g in grids):
        return dict(state="calendar_mismatch", scheduled_by_exchange=list(map(len, grids)))
    if not days:
        return dict(state="waiting", scheduled=0)
    bars = con.execute(
        """
        SELECT DISTINCT trade_date FROM market.daily_bar
        WHERE trade_date IN (SELECT unnest(?)) AND security_type='stock'
        AND quality_status='trusted' AND NOT coalesce(is_suspect,false)
        AND adjust_type='none' AND is_suspended IS FALSE AND close>0 AND open>0
        AND amount>0 AND volume>0
    """,
        [days],
    ).fetchall()
    states = con.execute(
        """
        SELECT DISTINCT trade_date FROM control.market.security_status_event
        WHERE trade_date IN (SELECT unnest(?)) AND source_name<>'' AND batch_id IS NOT NULL
    """,
        [days],
    ).fetchall()
    missing_bars = sorted(set(days) - {r[0] for r in bars})
    missing_status = sorted(set(days) - {r[0] for r in states})
    return dict(
        state="dates_present"
        if len(days) == 60 and not missing_bars and not missing_status
        else "waiting",
        scheduled=len(days),
        last_scheduled=days[-1],
        signal_dates=days[::20],
        missing_market_dates=missing_bars,
        missing_status_dates=missing_status,
    )


def verify(store, tag):
    files = replay.verified_files(store, tag)
    fingerprint = replay.digest(files)
    if tag == RELEASE and fingerprint != MARKET:
        raise ValueError("original release fingerprint changed")
    fits = {}
    for name, (suite, length, _, _) in FROZEN.items():
        start = ref.PERIODS["recent"].history - timedelta(days=270 if length == 260 else 0)
        trial = SUITES[suite][name]
        with duckdb.connect(
            config={
                "threads": 4,
                "memory_limit": "5GB",
                "max_temp_directory_size": "0B",
            }
        ) as con:
            replay.prepare_market(con, store, tag, start, CUTOFF)
            identity = replay.control_digest(con, start, CUTOFF)
            anchor = replay.reference_days(con)
            config, candidates, _ = replay.baseline(con, 94, anchor[-180:-60], anchor[-60:])
            if config["selection_policy"]["config_hash"] != "81b9e9d3":
                raise ValueError("changed training policy")
            sessions = [
                r[0] for r in con.execute("SELECT trade_date FROM sessions ORDER BY 1").fetchall()
            ]
            if sessions != sorted(set(sessions)) or len(sessions) < length + 60:
                raise ValueError("invalid session grid or insufficient prehistory")
            train = sessions[-length:]
            build_history(con, break_ambiguous_actions=True)
            evidence = daily_ics(con, train[0], train[-1])
            _, info = fit(candidates, {"close1": evidence}, train, trial)
            check_fit(name, train, info)
            fits[name] = dict(
                start=train[0], control_sha256=identity, contract=trial.contract(length), **info
            )
            if name == "plain":
                observations = coverage(con)
            if replay.control_digest(con, start, CUTOFF) != identity:
                raise ValueError("changed control facts during verification")
    if replay.verified_files(store, tag) != files:
        raise ValueError("release changed during verification")
    return dict(release=tag, market_sha256=fingerprint, fits=fits, date_coverage=observations)


def run(check_release=None):
    store = replay.WarmLayerStore()
    frozen = verify(store, RELEASE)
    comparison = None
    if check_release and check_release != RELEASE:
        comparison = verify(store, check_release)
    return dict(
        research_only=True,
        pit_verified=False,
        tradability_verified=False,
        survivorship_bias_resolved=False,
        frozen_at=FROZEN_AT,
        cutoff=CUTOFF,
        first_signal_session=FIRST,
        outcome="both_gates_closed",
        comparable_returns=False,
        frozen=frozen,
        checked_release=comparison,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-release", help="Also check a later warm release for drift")
    print(json.dumps(run(parser.parse_args().check_release), default=str, allow_nan=False))
