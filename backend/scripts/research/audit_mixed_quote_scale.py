"""Reproduce the first archive and audit every scale-only change against actual opening bars."""

import gzip
import json
from dataclasses import asdict
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path

from scripts.research import (
    mixed_candidate_queue as ranks,
    mixed_cash_account as ledger,
    mixed_cash_orders as orders,
    replay_mixed_accounts as study,
)

VERSION = "mixed_opening_scale_audit_v1"
BODY = "dd9b7eb2dac57fb39259bcbfa06ac078a6d1960939c7b3e1e3b092905b564ba6"
WITNESS = "20261228-1336-mixed-opening-scale.json.gz"
PACKED = "cdc5e83091a486443b07617cce2eac86182a246c1e6c259f4c36de08792ac517"
HASH = "9d40fc2290f77b7443138d84a81aff44eaf16c938efa064479f7925747545a06"


def encoded(data):
    return json.dumps(
        data, default=str, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode()


def audit(h, *, progress=None):
    """A receipt is published only if all original paths give the archived body byte for byte."""
    changes = []
    paths = fills = 0

    class Observer(ledger.Book):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.diffs = []

        def _fill(self, market, order, q, source, buys, sells):
            s = order.symbol
            price = market.record(s)[0].open
            if price.as_tuple() != q.fill_price.as_tuple():
                raise ValueError("unstable price at the fixed execution boundary")
            # Only this historical witness uses the presentation of the original warm cache.
            q = orders._cached_quote(
                self.setup.stress, s, market.day, q.side, price, abs(order.quantity),
            )
            if price != q.fill_price or not orders.asset(s).valid_price(price):
                raise ValueError("economic fill price drift")
            if price.as_tuple() != q.fill_price.as_tuple():
                exact = orders.TARIFFS[self.setup.stress].quote(
                    orders.asset(s), market.day, q.side, price, abs(order.quantity),
                )
                if exact != q:
                    raise ValueError("fee drift across equal decimals")
                self.diffs.append(dict(
                    i=len(self.fills), symbol=s, day=str(market.day), cached=str(q.fill_price),
                    observed=str(price),
                ))
            super()._fill(market, order, q, source, buys, sells)

        def outcome(self, expected):
            nonlocal fills, paths
            data = super().outcome(expected)
            if "blocked" in data:
                return data
            paths += 1
            fills += len(self.fills)
            if self.diffs:
                exact = list(self.fills)
                for diff in self.diffs:
                    i = diff["i"]
                    line = exact[i]
                    exact[i] = (*line[:5], D(diff["observed"]), *line[6:])
                changes.append(dict(
                    **asdict(self.setup), start=str(expected[0]), sessions=len(expected),
                    trades=data["trades"], archived=data["fills_sha256"],
                    precise=ledger.replay.digest(exact),
                    observations=self.diffs,
                ))
            return data

    orders._cached_quote.cache_clear()
    data = study.replay(
        h, names=ranks.NAMES, queues=ranks.queues, book_class=Observer,
        proof=dict(plan=study.PLAN, rank=ranks.VERSION), progress=progress,
    )
    if sha256(encoded(data)).hexdigest() != BODY:
        raise ValueError("original replay is not byte-identical")
    receipt = dict(
        version=VERSION, research_only=True, pit_verified=False, source_sha256=BODY,
        completed=paths, executions=fills, changes=changes,
    )
    if sha256(encoded(receipt)).hexdigest() != HASH:
        raise ValueError("changed observations for the frozen precision witness")
    return receipt


def witness():
    blob = (Path("data/backtests")/WITNESS).read_bytes()
    if sha256(blob).hexdigest() != PACKED:
        raise ValueError("changed compressed precision witness")
    return json.loads(gzip.decompress(blob))


def reconcile(result, receipt):
    """Verify a separate decoded reference in memory. Never modify the archived JSON file."""
    raw = encoded(result)
    if (
        receipt["source_sha256"] != BODY or receipt["version"] != VERSION
        or receipt["research_only"] is not True or receipt["pit_verified"] is not False
        or sha256(encoded(receipt)).hexdigest() != HASH or sha256(raw).hexdigest() != BODY
    ):
        raise ValueError("the witness must belong to the original first experiment")
    result = json.loads(raw)
    del raw
    keys = ("name", "interval", "offset", "supplemental", "stress")

    def key(window, row):
        return (window["start"], window["sessions"], *(row[k] for k in keys))

    indexed = {
        key(w, row): row for w in [result["continuous"], *result["windows"]]
        for row in w["accounts"] if "blocked" not in row
    }
    if (
        len(indexed) != receipt["completed"]
        or sum(r["trades"] for r in indexed.values()) != receipt["executions"]
    ):
        raise ValueError("wrong audit scope")

    def amended(diff):
        row = indexed.pop(key(diff, diff))
        before = row["fills_sha256"]
        if (
            before != diff["archived"] or before == diff["precise"]
            or diff["trades"] != row["trades"] or not diff["observations"]
        ):
            raise ValueError("unmatched archived fill digest")
        trace = row.get("trace")
        if trace is not None and ledger.replay.digest(trace["fills"]) != before:
            raise ValueError("archived trace changed")
        indices = set()
        for change in diff["observations"]:
            i = change["i"]
            old, actual = change["cached"], change["observed"]
            if (
                type(i) is not int or not 0 <= i < row["trades"] or i in indices
                or old == actual or D(old) != D(actual)
                or not orders.asset(change["symbol"]).valid_price(D(actual))
            ):
                raise ValueError("only equal prices with different decimal places are allowed")
            indices.add(i)
            if trace is not None:
                entry = trace["fills"][i]
                if (entry[1], entry[2], entry[5]) != (change["day"], change["symbol"], old):
                    raise ValueError("unexpected affected execution")
                entry[5] = actual
        if trace is not None and ledger.replay.digest(trace["fills"]) != diff["precise"]:
            raise ValueError("quote witness and updated trace disagree")
        row["fills_sha256"] = diff["precise"]

    for diff in receipt["changes"]:
        amended(diff)
    return result
