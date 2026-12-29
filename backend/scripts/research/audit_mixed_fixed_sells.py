"""Read-only check of two fixed sell examples. No market publication or account replay."""

import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_FLOOR, Decimal as D, localcontext
from hashlib import sha256

from app.repositories.raw import RawVendorSnapshotRepository
from app.utils.trading_session import SHANGHAI
from scripts.ingest.collect_002013_exchange import _control
from scripts.ingest.collect_baostock_execution_evidence import DATASET, SOURCE, Request

CUTOFF = datetime.fromisoformat("2026-12-29T00:32:23.888151+00:00")
EVIDENCE = "5bed0779be1a0df471e64abe1a8fa13118b67a3d4337a319bf8367f05775348e"
EXAMPLES = "b1742a98c2ef13e8b327d8467bbadf8a7e52e38633336bfaf7aed62fe3e34407"
MARKET = "5b0348c45af1bb6f866c929253f557737443d0aa8470ca40771b553ff6a1d4af"
COLUMNS = ("open", "high", "low", "close", "volume", "amount")
TICK = D("0.01")
STEP = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class Receipt:
    batch_id: int
    snapshot_id: int
    frequency: str
    size: int
    sha256: str
    observed: str
    finished: str


@dataclass(frozen=True, slots=True)
class Case:
    symbol: str
    day: date
    shares: int
    anchor: D
    trigger: D
    market: tuple[D, ...]  # Frozen trusted, unadjusted daily observation. No fresh quote.
    limits: tuple[str, str]
    outcome: tuple[str, ...]
    daily: Receipt
    minutes: Receipt


CASES = (
    Case(
        "601398.SH", date(2026, 1, 23), 700, D("7.8300"), D("7.20"),
        (D("7.2700"), D("7.2900"), D("7.1700"), D("7.2100"), D(377013409), D("2724246963.54")),
        ("6.54", "8.00"), ("filled", "7.20", "15.13"),
        Receipt(
            24030, 21537, "d", 542,
            "d76c4882610790b2c5f42556257e8958ebac122cb594d7d20725f7b00e1d280c",
            "2026-12-29T00:31:48.254439+00:00", "2026-12-29T00:31:48.255927+00:00",
        ),
        Receipt(
            24031, 21538, "5", 5825,
            "8adcadcfc6bbca1dd7c0c7594a4ad084630905798469b1e8d6eaf8ea59e924ee",
            "2026-12-29T00:31:48.764141+00:00", "2026-12-29T00:31:48.765161+00:00",
        ),
    ),
    Case(
        "600887.SH", date(2026, 1, 27), 100, D("28.7700"), D("26.46"),
        (D("26.6900"), D("26.7800"), D("26.3700"), D("26.3700"), D(67826730), D("1798337885.99")),
        ("24.01", "29.35"), ("no_rebound",),
        Receipt(
            24032, 21539, "d", 546,
            "c2a0143de941ea0bceccdcb005afeb3f90bf7ae18a00852909e6dcf22ad066ae",
            "2026-12-29T00:31:48.955231+00:00", "2026-12-29T00:31:48.955907+00:00",
        ),
        Receipt(
            24033, 21540, "5", 5975,
            "4c40091feae15632bd1c701d5fc33403325738411189fa4a9edec4c29d06cdee",
            "2026-12-29T00:31:49.394900+00:00", "2026-12-29T00:31:49.395490+00:00",
        ),
    ),
)


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _check_scope():
    examples = []
    for c in CASES:
        if (c.anchor*D(".92")).quantize(TICK, ROUND_FLOOR) != c.trigger:
            raise ValueError("changed anchor or threshold")
        key = (str(c.day), c.symbol, str(c.day), str(c.trigger), c.shares)
        prices = tuple(str(c.market[i]) for i in (0, 2, 3))
        examples.extend([(*key, "possible", *prices, *c.limits), (*key, *c.outcome)])
    market = [[c.symbol, str(c.day), *map(str, c.market)] for c in CASES]
    ids = [r for c in CASES for r in (c.daily, c.minutes)]
    if (
        sha256(_encoded(examples)).hexdigest() != EXAMPLES
        or sha256(_encoded(market)).hexdigest() != MARKET
        or sha256(_encoded([r.sha256 for r in ids])).hexdigest() != EVIDENCE
        or len({r.snapshot_id for r in ids}) != 4 or len({r.batch_id for r in ids}) != 4
    ):
        raise ValueError("changed examples or capture set")


def _read(db, case, receipt):
    b, v = RawVendorSnapshotRepository().get_capture_references(
        db, batch_id=receipt.batch_id, snapshot_id=receipt.snapshot_id,
    )
    req = Request(case.symbol, case.day, case.day, receipt.frequency)
    params = dict(
        **req.parameters(), observed_at_utc=receipt.observed, response_sha256=receipt.sha256,
        research_scope="raw_only", pit_verified=False,
    )
    n = 1 if receipt.frequency == "d" else 48
    observed = datetime.fromisoformat(receipt.observed)
    if (
        b is None or v is None or b.id != receipt.batch_id or v.batch_id != b.id
        or v.id != receipt.snapshot_id or v.snapshot_date != case.day
        or b.dataset != DATASET or v.dataset != DATASET
        or b.source_name != SOURCE or v.source_name != SOURCE or b.source_type != "api"
        or b.status != "success" or b.error_message is not None or b.file_path is not None
        or (b.row_count, b.accepted_count, b.rejected_count) != (n, n, 0)
        or b.request_params != params or b.request_params["pit_verified"] is not False
        or not b.finished_at or b.finished_at.astimezone(UTC).isoformat() != receipt.finished
        or not datetime.combine(case.day, time(15), SHANGHAI) <= observed <= b.started_at
        <= b.finished_at < CUTOFF
    ):
        raise ValueError("unavailable or inconsistent execution receipt")
    payload = v.raw_payload
    encoded = _encoded(payload)
    fields = req.fields.split(",")
    if (
        v.row_hash != receipt.sha256 or sha256(encoded).hexdigest() != v.row_hash
        or len(encoded) != receipt.size or not isinstance(payload, dict)
        or payload.get("request") != req.parameters() or payload.get("fields") != fields
        or payload.get("error_code") != "0" or payload.get("error_message") != ""
        or not isinstance(payload.get("rows"), list) or len(payload["rows"]) != n
    ):
        raise ValueError("unexpected or changed execution evidence")
    rows = []
    for values in payload["rows"]:
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise ValueError("non-text capture values")
        row = dict(zip(fields, values, strict=True))
        if (
            row["date"] != str(case.day) or row["code"] != req.vendor_code
            or row["adjustflag"] != "3"
        ):
            raise ValueError("unexpected security, adjustment or day")
        rows.append(row)
    return rows


def _bar(row):
    if not all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", row[k]) for k in COLUMNS):
        raise ValueError("invalid numeric capture")
    values = tuple(D(row[k]) for k in COLUMNS)
    o, high, low, close, volume, amount = values
    if (
        not 0 < low <= min(o, close) <= max(o, close) <= high
        or any(p % TICK for p in values[:4]) or volume <= 0 or volume % 1 or amount <= 0
    ):
        raise ValueError("invalid OHLC, price grid, shares or amount")
    return values


def _ends(day):
    return [
        datetime.combine(day, start, SHANGHAI)+STEP*i
        for start in (time(9, 30), time(13)) for i in range(1, 25)
    ]


def _timing(ends, bars, trigger, *, inclusive):
    """Compare distinct buckets only. The lunch break adds time but no trading buckets."""
    hits = [i for i, bar in enumerate(bars) if bar[2] < trigger or inclusive and bar[2] == trigger]
    if not hits:
        return {"touch_buckets": 0, "first": None}
    hit = hits[0]
    later = [i for i in range(hit+1, len(bars)) if bars[i][1] > trigger]
    # Opening/closing auction boundaries cannot establish continuous-session opportunities.
    ordinary = [i for i in later if i != 47]
    same = [i for i in ordinary if (i < 24) == (hit < 24)]
    gap = [i for i in ordinary if i > hit+1]

    def bucket(i):
        end = ends[i]
        return dict(
            start=(end-STEP).strftime("%H:%M"), end=end.strftime("%H:%M"),
            low=bars[i][2], high=bars[i][1], auction_boundary=i in (0, 47),
        )

    return dict(
        touch_buckets=len(hits), first=bucket(hit), later_strict=len(later),
        first_later=bucket(later[0]) if later else None,
        last_later=bucket(later[-1]) if later else None,
        closing_boundary=47 in later, later_regular=len(ordinary),
        adjacent_regular=hit+1 in ordinary, later_regular_same_session=len(same),
        later_regular_after_lunch=len(ordinary)-len(same),
        after_one_intervening_bucket=len(gap), first_after_gap=bucket(gap[0]) if gap else None,
    )


def _audit(db, case):
    daily, = _read(db, case, case.daily)
    if daily["tradestatus"] != "1" or daily["isST"] != "0":
        raise ValueError("unverified daily trading status")
    peer = _bar(daily)
    rows = _read(db, case, case.minutes)
    ends = _ends(case.day)
    if [r["time"] for r in rows] != [t.strftime("%Y%m%d%H%M%S000") for t in ends]:
        raise ValueError("missing, shifted or duplicate intraday labels")
    bars = [_bar(r) for r in rows]
    aggregate = (
        bars[0][0], max(r[1] for r in bars), min(r[2] for r in bars), bars[-1][3],
        sum(r[4] for r in bars), sum(r[5] for r in bars),
    )

    def delta(values):
        return {k: v-m for k, v, m in zip(COLUMNS, values, case.market, strict=True) if v != m}

    return dict(
        symbol=case.symbol, day=case.day, shares=case.shares, anchor=case.anchor,
        trigger=case.trigger, archived_scenario=case.outcome[0], inferred_bands=case.limits,
        market=case.market, daily=peer, aggregate=aggregate,
        daily_minus_market=delta(peer), aggregate_minus_market=delta(aggregate),
        bucket_count=len(bars), complete_match=peer == aggregate == case.market,
        at_or_below=_timing(ends, bars, case.trigger, inclusive=True),
        strictly_below=_timing(ends, bars, case.trigger, inclusive=False),
        receipts=[asdict(case.daily), asdict(case.minutes)],
    )


def run():
    """Audit four preselected receipts. Never load orders, alter accounts or infer execution."""
    with localcontext(prec=38):
        _check_scope()
        with _control() as db:
            cases = [_audit(db, c) for c in CASES]
    return dict(
        version="mixed_fixed_sell_evidence_v1", research_only=True, ex_post=True,
        pit_verified=False, execution_verified=False, automatic_promotion=False,
        read_scope="four_pinned_raw_receipts", market_observation_sha256=MARKET,
        cutoff_utc=CUTOFF.isoformat(), evidence_sha256=EVIDENCE, columns=COLUMNS,
        archive="20261228-1352-mixed-conditional.json.gz", archive_reopened=False,
        archive_sha256="ccbd77ac6f38fc9d3acaeda3f0346980805c83d2c53783eda33822e1ad57c25e",
        account_sha256="a613489e292974da43184f18de81337a42c27779d8224b6ba940f10528e70b52",
        account=dict(
            name="core_limit", interval=60, offset=0, supplemental=False, stress=False,
            start="2025-12-30", end="2026-12-25", sessions=240, first_buys="2025-12-31",
        ),
        examples_sha256=EXAMPLES, market_requeried=False, source="hithink_finance_dump",
        release="20261226-1755-delisted-daily-backfill", market_source_count=1,
        clock="Asia/Shanghai", nominal_ends=["09:35-11:30", "13:05-15:00"],
        boundary_ends=["09:35", "15:00"], continuous_cutoff="14:57",
        cross_bucket_only=True, lunch_counts_as_bucket=False, same_day_only=True, cases=cases,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
