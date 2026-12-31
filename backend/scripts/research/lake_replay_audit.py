"""Offline DuckLake comparison: same pinned market, calendars, tariffs and accounts."""

import argparse
import gzip
import json
import re
from decimal import Context, localcontext
from hashlib import sha256
from pathlib import Path
from time import monotonic

from scripts.research import replay_pure_stock as base

CONTROL = ("old", "inc_stocks", "exit_daily")
SEALED = (
    "20261228-1830-pure-stock.json.gz",
    "a5b33b454db5fd4c73b55cf338668b9244a0e62778e6b2653bb3bdf245413020",
    "8fd6fe7869b1850861bb17370f001b3a69c52b933ab36ce29bf7df08311169d8",
)
FOLDER = Path("data/backtests")
study = base.study


class AuditedBook(base.Book):
    """Hash the ordered daily close, including pending instructions and failed accounts."""

    def __init__(self, setup, market, *, trace=False):
        super().__init__(setup, market, trace=trace)
        self.chain = sha256()

    def step(self, market, candidates):
        if self.failure is not None:
            return
        i, j = len(self.fills), len(self.log)
        super().step(market, candidates)
        due = self.stocks.receivable
        value = self.equity[-1] if self.equity else None
        if not self.failure:
            mv = sum(n * self.prices[s] for s, n in self.holdings.items())
            if (
                self.fund_mv
                or self.fund_cash
                or self.funds.receivable
                or self.cash
                != study.ledger.INITIAL + self.stock_cash + self.stocks._paid - self.stocks._tax
                or self.cash < sum(o.reserve for o in self.pending)
                or value != self.cash + mv + due
                or any(n <= 0 for n in self.holdings.values())
            ):
                raise ValueError(f"unbalanced pure account {self.setup} {market.day}")
        state = (
            market.day,
            self.failure,
            value,
            self.cash,
            self.stocks._paid,
            self.stocks._tax,
            due,
            tuple(self.fees.items()),
            sorted(self.holdings.items()),
            sorted(self.prices.items()),
            self.pending,
            self.fills[i:],
            self.log[j:],
        )
        self.chain.update(repr(state).encode("utf8"))

    def outcome(self, expected):
        return dict(
            super().outcome(expected),
            path_sha256=self.chain.hexdigest(),
            closes=len(self.days),
        )


def inputs():
    from scripts.research.replay_pure_rights import _panel

    start = monotonic()
    print("validating local price and status receipts", flush=True)
    h = study.venue.history(study.load_market())
    print("market", base.digest(h.proof), flush=True)
    panel_start = monotonic()
    menus, panel = base.prepare(h, progress=base._progress("panel"))
    if base.digest(_panel(h.days[-study.venue.SAMPLE :], h, menus)) != base.PANEL:
        raise ValueError("changed lag, rank or panel")
    replay_start = monotonic()
    print("panel seconds", round(replay_start - panel_start, 2), flush=True)
    return h, menus, panel_start - start, replay_start - panel_start


def run(names=CONTROL, book=AuditedBook, *, prepared=None):
    h, menus, history, panel = prepared if prepared is not None else inputs()
    replay_start = monotonic()
    raw = study.replay(
        h,
        names=names,
        queues=lambda rows, ids, funds, extra: dict.fromkeys(names, extra),
        proof=dict(tariff="huaxin", panel_sha256=base.PANEL),
        book_class=book,
        progress=base._progress("replay"),
        extra_stocks=menus,
    )
    stop = monotonic()
    result = base.encoded(raw)
    paths = []
    for section in [result["continuous"], *result["windows"]]:
        stream = []
        for row in section["accounts"]:
            stream.append([row.pop("closes"), row.pop("path_sha256")])
        paths.append(stream)
    verified = base.verify_paths(result, base.archives._open(*SEALED), CONTROL)
    print("verified", verified, flush=True)
    return dict(
        version="lake_pure_replay_v1",
        research_only=True,
        automatic_promotion=False,
        proof=verified,
        paths=paths,
        result=result,
        seconds=dict(
            history=history,
            panel=panel,
            execution=stop - replay_start,
            total=history + panel + stop - replay_start,
        ),
    )


def check(other, current):
    """The controls-only run has identical batch queries as well as identical books."""
    for key in ("proof", "paths", "result"):
        if other[key] != current[key]:
            if key == "paths":
                for i, (a, b) in enumerate(zip(other[key], current[key], strict=True)):
                    for j, (x, y) in enumerate(zip(a, b, strict=True)):
                        if x != y:
                            raise ValueError(f"daily chain mismatch at period {i}, account {j}")
            raise ValueError(f"DuckLake diverged: {key}")
    return sum(n for group in current["paths"] for n, _ in group)


def archive(prefix, label, data):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{4}", prefix):
        raise ValueError("expected local timestamp")
    target = FOLDER / f"{prefix}-lake-{label}.json.gz"
    blob = json.dumps(
        data, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()
    packed = gzip.compress(blob, compresslevel=5, mtime=0)
    if len(packed) > 16_000_000:
        raise ValueError("local research receipt too large")
    with target.open("xb") as f:
        f.write(packed)
    if gzip.decompress(target.read_bytes()) != blob:
        raise ValueError("research receipt readback failed")
    print(target, len(packed), sha256(packed).hexdigest(), sha256(blob).hexdigest(), flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--store", required=True)
    ap.add_argument("--compare", help="local source archive timestamp, enables DuckLake")
    ap.add_argument("--candidates", action="store_true")
    args = ap.parse_args()
    with localcontext(Context(prec=28)):
        if not args.compare:
            if args.candidates:
                ap.error("require paired verified source for candidates")
            data = run()
            print(data["seconds"], flush=True)
            archive(args.store, "source", data)
            return
        if not re.fullmatch(r"[0-9]{8}-[0-9]{4}", args.compare):
            ap.error("invalid source timestamp")
        from scripts.research import lake_market, lake_pure_policy as policy

        ref = FOLDER / f"{args.compare}-lake-source.json.gz"
        contents = ref.read_bytes()
        previous = json.loads(gzip.decompress(contents))
        with lake_market.snapshot() as version:
            prepared = inputs()
            data = run(prepared=prepared)
            closes = check(previous, data)
            print("identical closes", closes, data["seconds"], flush=True)
            data.update(snapshot=version, closes=closes, source_sha256=sha256(contents).hexdigest())
            if args.candidates:
                trial = run(policy.NAMES, policy.Book, prepared=prepared)
                for a, b in zip(data["paths"], trial["paths"], strict=True):
                    if b[: len(a)] != a:
                        raise ValueError("candidate batch changed control books")
                trial.update(
                    snapshot=version,
                    plan=policy.PLAN,
                    policy=policy.VERSION,
                    source_sha256=data["source_sha256"],
                )
        archive(args.store, "control", data)
        if args.candidates:
            archive(args.store, "trial", trial)


if __name__ == "__main__":
    main()
