"""Fill only the consecutive missing sessions in the original main-board trend audit."""

import argparse
import hashlib
import json
import socket
from datetime import date, datetime
from importlib import import_module
from itertools import batched, groupby
from pathlib import Path
from types import SimpleNamespace

from scripts.ingest import (
    collect_main_board_evidence as recent,
    collect_stock_fill_gaps as writer,
)
from scripts.research import audit_main_board_fills as audit

ARCHIVE = "20261228-0944-main-board-reconciled.json"
SHA256 = "f88b4898f5443c8ac76db5dbb85e0832961b83732f62dd3a48b4c09fa2329019"
KEYS = "fc27525c5a96b2f80b78601c56ecc3267e5b78cd93c7a4ed5ad69562862f0874"
MISSING = "a60b8533270ce740b3bbccd0bb45829d49999fc54bc6c201ce3b8d9924dd114f"
RANGES = "6ce32e38c8756a642f3c10b535346f010271012418a1be4c9a3b5b62e7de2e45"


def observe(cutoff=None):
    data = json.loads(recent.encoded(audit.run(cutoff, continuous_gaps=True)))
    row = data["coverage"]["continuous"]["trend"]
    keys = [(s, date.fromisoformat(d)) for s, d in row.pop("gaps")]
    if (
        row.pop("gaps_sha256") != audit.replay.digest(keys)
        or keys != sorted(set(keys)) or len(keys) != row["missing"]
        or row["missing_sha256"] != audit.replay.digest(sorted(keys, key=lambda x: x[::-1]))
        or row["keys_sha256"] != KEYS or sum(row["counts"].values()) + len(keys) != 7530
        or (row["completed"], row["fills"], row["inferred"], row["unique"])
        != (47, 7776, 7567, 7530) or sum(row["weighted"].values()) != 7567
        or recent.focus(data)
    ):
        raise ValueError("changed main-board execution coverage")
    return data, keys


def ranges(keys, calendar):
    """Partition the frozen gaps. Neither intervening sessions nor date holes are requested."""
    if not calendar or calendar != sorted(set(calendar)) or keys != sorted(set(keys)):
        raise ValueError("invalid trading calendar or gaps")
    sequence = {d: i for i, d in enumerate(calendar)}
    requests = []
    for s, rows in groupby(keys, key=lambda x: x[0]):
        run = []
        for _, d in rows:
            if d not in sequence or not audit.scope.ordinary(s) or audit.scope.pre_merger(s, d):
                raise ValueError("unexpected date or board")
            if run and (sequence[d] != sequence[run[-1]]+1 or (d-run[0]).days > 30):
                requests.append(writer.vendor.SessionRequest(s, run[0], run[-1], "d", tuple(run)))
                run = []
            run.append(d)
        requests.append(writer.vendor.SessionRequest(s, run[0], run[-1], "d", tuple(run)))
    if [(r.symbol, d) for r in requests for d in r.sessions] != keys:
        raise ValueError("request expansion")
    return requests


def historical(anchor, days):
    previous, gaps = observe(datetime.fromisoformat(anchor["as_of"]))
    groups = ranges(gaps, days)
    if (
        hashlib.sha256(recent.encoded(previous).encode()).hexdigest() != SHA256
        or previous["coverage"]["continuous"]["trend"]["missing_sha256"] != MISSING
        or len(gaps) != 7136 or len(groups) != 2585
        or audit.replay.digest([(r.symbol, r.sessions) for r in groups]) != RANGES
    ):
        raise ValueError("changed source archive or frozen intervals")
    return set(gaps)


def plan(anchor, snapshot, frozen, pending, days):
    if (
        not set(pending) <= frozen
        or datetime.fromisoformat(snapshot["as_of"]) < datetime.fromisoformat(anchor["as_of"])
        or any(anchor[k] != snapshot[k] for k in (
            "market_sha256", "quotes_sha256", "replay_sha256", "release", "version",
            "status_sha256", "ex_post", "pit_verified", "research_only", "tradability_verified",
            "survivorship_bias_resolved",
        ))
    ):
        raise ValueError("unverified source or expanded scope")
    todo = ranges(pending, days)
    if len(todo) > 2585:
        raise ValueError("request count exceeds original cap")
    return list(batched(todo, 8, strict=False))


class EvidenceSocket(socket.socket):
    """An empty read is EOF, even if the peer omitted the end-of-message marker."""

    def recv(self, *args, **kwargs):
        data = super().recv(*args, **kwargs)
        if not data:
            self.close()
            raise ConnectionError("provider closed the evidence stream")
        return data


def append_sessions(groups, sdk):
    """Single-purpose CLI. Scope the EOF adapter to the provider's socket module."""
    net = sdk.util.socketutil
    if net.socket is not socket or getattr(net.context, "default_socket", None) is not None:
        raise RuntimeError("requires a fresh, dedicated provider session")
    net.socket = SimpleNamespace(
        socket=EvidenceSocket, AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM,
    )
    try:
        for batch in batched(groups, 64, strict=False):
            try:
                writer._append_groups(batch, sdk)
            finally:
                current = getattr(net.context, "default_socket", None)
                if current is not None:
                    current.close()
                    net.context.default_socket = None
    finally:
        net.socket = socket


def run(*, collect=False):
    anchor = recent.risk.read_archive((Path("data/backtests") / ARCHIVE).read_bytes(), SHA256)
    audit.path()
    days = audit.carry.verify_status()
    frozen = historical(anchor, days)
    current, pending = observe()
    groups = plan(anchor, current, frozen, pending, days)
    print(recent.encoded(dict(
        batches=len(groups), requests=sum(map(len, groups)), sessions=len(pending),
    )), flush=True)
    if groups and collect:
        try:
            append_sessions(groups, import_module("baostock"))
            current, pending = observe()
            if plan(anchor, current, frozen, pending, days):
                raise RuntimeError("incomplete history collection")
        finally:
            historical(anchor, days)
    return current


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    args = parser.parse_args()
    print(recent.encoded(run(collect=args.collect)))
