"""Alternative research targets. All selection gates still apply on each fit's own data."""

from dataclasses import asdict, dataclass, replace
from decimal import Decimal

from scripts.factors.backfill_warm_factors import KNOWN_FACTORS
from scripts.research import compare_stock_risk_filters as ref, replay_dynamic_stock_pool as replay
from scripts.research.diagnose_stock_factors import frozen_selection
from scripts.research.dynamic_stock_universe import _rank_ics, _training_return, daily_ics

LONG_TRAIN = 260
HOLD = 20
VOLATILITY = frozenset({"volatility_5", "volatility_20", "residual_volatility_60"})


@dataclass(frozen=True)
class Trial:
    label: str
    top_n: int = 20
    buffer: bool = False
    group_volatility: bool = False
    train_days: int | None = None

    def contract(self, length):
        """Separate the realized trial from the original one-day selection policy."""
        entry, exit_price = "close_t", "close_t+1"
        if self.label == "intraday":
            entry = "open_t+1"
        elif self.label == "open20":
            entry, exit_price = "open_t+1", "open_t+21"
        return dict(
            **asdict(replace(self, train_days=length)),
            entry=entry,
            exit=exit_price,
            contiguous_through=21 if self.label in {"matched", "open20"} else 1,
            sampling="every_20_back_from_last_mature" if self.label in SPARSE else "daily",
            one_vote_members=sorted(VOLATILITY) if self.group_volatility else [],
        )


SUITES = {
    "portfolio": {
        "plain": Trial("close1"),
        "keep40": Trial("close1", buffer=True),
        "vol_group": Trial("close1", group_volatility=True),
        "top30": Trial("close1", top_n=30),
        "top50": Trial("close1", top_n=50),
        "intraday": Trial("intraday"),
    },
    "horizon": {
        "long_daily": Trial("close1"),
        "sparse": Trial("sparse"),
        "matched": Trial("matched"),
        "open20": Trial("open20"),
    },
    "stability": {
        "long_daily": Trial("close1", train_days=LONG_TRAIN),
        "daily240": Trial("close1", train_days=LONG_TRAIN - HOLD),
        "daily280": Trial("close1", train_days=LONG_TRAIN + HOLD),
        "long_group": Trial("close1", group_volatility=True, train_days=LONG_TRAIN),
    },
}
SPARSE = {"sparse", "matched", "open20"}


def group_weights(specs):
    """Scale others by k instead of rounding the group members to 1/k."""
    if any(s.weight != 1 for s in specs):
        raise ValueError("expected unit training weights")
    k = sum(s.factor_name in VOLATILITY for s in specs)
    if k < 2:
        return specs
    return [s if s.factor_name in VOLATILITY else replace(s, weight=Decimal(k)) for s in specs]


def grid(train, label):
    """(signal, entry, exit) sessions. Latest open20 endpoint is the final training open."""
    if label in SPARSE:
        if len(train) != LONG_TRAIN:
            raise ValueError("sparse labels require 260 training days")
        starts = range(len(train) - HOLD - 2, -1, -HOLD)
        return [
            (
                train[i],
                train[i if label != "open20" else i + 1],
                train[i + HOLD + 1 if label == "open20" else i + 1],
            )
            for i in reversed(starts)
        ]
    if label not in {"close1", "intraday"}:
        raise ValueError("unknown training label")
    return [
        (d, end if label == "intraday" else d, end)
        for d, end in zip(train, train[1:], strict=False)
    ]


def alternative_ics(con, label, dates):
    """Compute only scheduled, mature pairs. Keep O20 and matched C1 on identical rows."""
    if label not in {"matched", "open20", "intraday"}:
        raise ValueError("unsupported label")
    extra = ""
    numerator, denominator = "n.close", "a.adjusted_open"
    if label != "intraday":
        extra = """
            JOIN label_bars z ON z.symbol=a.symbol AND z.seq=a.seq+20
                             AND z.segment=a.segment
        """
        if label == "matched":
            denominator = "p.close"
        else:
            numerator = "z.adjusted_open"
    # The signal and next day both exist, so belong to the same price segment.
    con.create_function("training_return", _training_return)
    try:
        con.execute(
            f"""
            CREATE TEMP TABLE pairs AS
            SELECT p.trade_date, {", ".join(f"p.{k}" for k in KNOWN_FACTORS)},
                   training_return({numerator}::VARCHAR, {denominator}::VARCHAR)
                       ::DECIMAL(38,30) AS forward_return
            FROM panel p JOIN panel n ON n.symbol=p.symbol AND n.seq=p.seq+1
            JOIN label_bars a ON a.symbol=n.symbol AND a.seq=n.seq
            {extra}
            WHERE p.trade_date IN (SELECT unnest(?))
        """,
            [dates],
        )
    finally:
        con.remove_function("training_return")
    try:
        counts = con.execute("""
            SELECT trade_date, count(*) FROM temp.pairs GROUP BY trade_date ORDER BY trade_date
        """).fetchall()
        if [d for d, _ in counts] != dates:
            raise ValueError("missing training label cross-section")
        return _rank_ics(con), counts
    finally:
        con.execute("DROP TABLE temp.pairs")


def training_evidence(con, days, length):
    refits = range(length, len(days), ref.TEST)
    daily = daily_ics(con, days[0], days[refits[-1] - 1])
    if length == LONG_TRAIN + HOLD:
        return dict(close1=daily), []
    if length == ref.TRAIN:
        intraday, counts = alternative_ics(con, "intraday", days[: refits[-1] - 1])
        return dict(close1=daily, intraday=intraday), counts
    dates = sorted({d for i in refits for d, _, _ in grid(days[i - length : i], "open20")})
    paired, counts = alternative_ics(con, "matched", dates)
    held, observed = alternative_ics(con, "open20", dates)
    if counts != observed:
        raise ValueError("unpaired training targets")
    return dict(close1=daily, sparse=daily, matched=paired, open20=held), counts


def fit(candidates, evidence, train, trial):
    if trial.train_days and trial.train_days != len(train):
        raise ValueError("training length mismatch")
    schedule = grid(train, trial.label)
    # The union of future refits also contains dates inside this fit whose O20
    # endpoint is too late. Whitelist the exact grid BEFORE calling the selector.
    sliced = {
        k: {d: series[d] for d, _, _ in schedule if d in series}
        for k, series in evidence[trial.label].items()
    }
    specs, info = frozen_selection(candidates, sliced, train)
    if trial.group_volatility:
        specs = group_weights(specs)
    info.update(
        label=trial.label,
        observations={k: len(v) for k, v in sliced.items()},
        evidence_sha256=replay.digest({k: list(v.items()) for k, v in sliced.items()}),
        grid_sha256=replay.digest(schedule),
        first_pair=schedule[0],
        last_pair=schedule[-1],
        weights={s.factor_name: s.weight for s in specs},
    )
    if trial.label == "matched":
        info["path_required_through"] = train[-1]
    info["fit_sha256"] = replay.digest([trial.contract(len(train)), info])
    return specs, info
