"""Conservative ordinary A-share research universe and census of earlier target tapes."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

import duckdb

from app.market.stock_board import stock_board
from scripts.research import (
    challenge_small_stock_downside as low,
    challenge_small_stock_drawdown as risk,
    compare_stock_rejection_factors as study,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
)
from scripts.research.stock_status_audit import _read_status

MERGER = date(2021, 4, 6)
VERSION = "ordinary-sh-sz-dated-v1"
TARGETS = (
    ("20261228-0605-small-matched-plans.json", carry.DECISIONS, "decisions"),
    ("20261228-0709-small-downside-exact.json", low.ARCHIVE, "selections"),
)


@lru_cache(maxsize=10000)
def ordinary(symbol):
    return symbol == symbol.upper() and small.main_board(symbol)


def pre_merger(symbol, day):
    return day < MERGER and symbol.endswith(".SZ") and "002001" <= symbol[:6] <= "004999"


@dataclass(frozen=True)
class Listing:
    symbol: str
    raw: str
    venue: str
    kind: str
    currency: str
    listed: date | None
    delisted: date | None

    def valid(self, day):
        # Some historical delisted records carry a fully qualified raw code.
        return (
            self.venue in {"SH", "SZ"} and self.symbol.endswith("." + self.venue)
            and self.raw in (self.symbol, self.symbol[:6])
            and self.kind == "stock" and self.currency == "CNY"
            and self.listed is not None and self.listed <= day
            and (self.delisted is None or day < self.delisted)
        )


@dataclass(frozen=True)
class Universe:
    master: dict[str, Listing]
    sha256: str

    def admits(self, symbol, day):
        entry = self.master.get(symbol)
        return (
            entry is not None and entry.symbol == symbol and ordinary(symbol)
            and not pre_merger(symbol, day) and entry.valid(day)
        )

    def can_add(self, symbol, day, status):
        return self.admits(symbol, day) and status == "normal"


def catalog(con):
    rows = con.execute("""
        SELECT symbol,raw_symbol,exchange,security_type,currency,list_date,delist_date
        FROM control.market.security ORDER BY ALL
    """).fetchall()
    entries = {r[0]: Listing(*r) for r in rows}
    if not entries or len(entries) != len(rows):
        raise ValueError("empty or ambiguous security identity")
    return Universe(entries, replay.digest(rows))


def verify_days(con, days):
    if not days or days != sorted(set(days)):
        raise ValueError("invalid trading dates")
    for venue in ("SH", "SZ"):
        found = con.execute("""
            SELECT trade_date FROM control.market.trading_calendar
            WHERE exchange=? AND is_open AND trade_date BETWEEN ? AND ? ORDER BY trade_date
        """, [venue, days[0], days[-1]]).fetchall()
        if days != [r[0] for r in found]:
            raise ValueError("inconsistent mainland exchange calendar")


def historical_targets(days):
    paths = {}
    for filename, sha, key in TARGETS:
        report = risk.read_archive((Path("data/backtests") / filename).read_bytes(), sha)
        seen = []
        for label in study.PERIODS:
            for stamp, group in report["periods"][label][key]:
                day = date.fromisoformat(stamp)
                seen.append(day)
                for name, record in group.items():
                    symbols = record[0] if key == "decisions" else record
                    paths.setdefault(name, []).extend((s, day) for s in symbols)
        if seen != days:
            raise ValueError("changed target calendar")
    return paths


def census(universe, rows, states):
    boards, observed, reasons = Counter(), Counter(), Counter()
    excluded = 0
    for s, d in rows:
        state = states.get((s, d), "unknown")
        boards[str(stock_board(s))] += 1
        observed[state] += 1
        if not ordinary(s):
            reasons["outside_main"] += 1
        if pre_merger(s, d):
            reasons["before_merger"] += 1
        if s not in universe.master or not universe.master[s].valid(d):
            reasons["identity_or_date"] += 1
        if state != "normal":
            reasons["non_normal"] += 1
        excluded += not universe.can_add(s, d, state)
    return dict(
        targets=len(rows), distinct=len({s for s, d in rows}), boards=boards,
        statuses=observed, overlapping_reasons=reasons, excluded=excluded,
    )


def run():
    days = carry.verify_status()
    paths = historical_targets(days)
    keys = sorted({k for rows in paths.values() for k in rows})
    symbols, sessions = zip(*keys, strict=True)
    with duckdb.connect(config={
        "threads": 2, "memory_limit": "1GB", "max_temp_directory_size": "0B",
    }) as con:
        con.execute("ATTACH 'data/stock_master.duckdb' AS control (READ_ONLY)")
        verify_days(con, days)
        universe = catalog(con)
        cursor = con.execute("""
            WITH wanted AS (SELECT unnest(?) symbol, unnest(?) trade_date)
            SELECT symbol,trade_date,status,source_name,batch_id
            FROM control.market.security_status_event JOIN wanted USING(symbol,trade_date)
            ORDER BY ALL
        """, [list(symbols), list(sessions)])
        states, evidence = _read_status(cursor, keys)
        result = {k: census(universe, rows, states) for k, rows in paths.items()}
        if universe.sha256 != catalog(con).sha256 or carry.status_digest(con, days) != carry.STATUS:
            raise ValueError("changed reference data during eligibility census")
    return dict(
        version=VERSION, research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, catalog_sha256=universe.sha256,
        calendar_sha256=replay.digest(days), status_sha256=carry.STATUS, evidence=evidence,
        targets={name: sha for name, sha, _ in TARGETS}, census=result,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
