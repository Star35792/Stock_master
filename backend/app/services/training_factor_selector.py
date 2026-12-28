"""Per-window training factor selection for rolling walk-forward runs.

Implements the ``training_ic_v1`` policy defined in
``aiDoc/plans/20261024-1522-training-window-selection-plan.md``: every
candidate factor is scored with daily RankIC1 computed **only** from
training-window factor values and forward-adjusted closes, then maintained
or rejected against pre-registered thresholds.  A factor whose training
direction conflicts with its prior direction is rejected unless the training
window is long enough to justify a flip; the selector never invents
directions from thin evidence.  If fewer than ``min_surviving_factors``
candidates survive, the whole window fails closed — the caller aborts the
rolling run instead of silently falling back to the full candidate pool.

Known scope limitations (declared, not hidden): forward returns come from the
curated ``market.prices_qfq`` layer with exchange-calendar alignment, which is
a different (stricter) methodology than the LEAD(1) evidence in
``compute_warm_factor_ic.py``; the two are not numerically comparable.  All
thresholds are authored, not estimated, and must not be tuned against
test-window returns.

``training_ic_v2`` (2026-12-28 independent review, see
``aiDoc/research/20261228-0940-training-ic-v1-independent-review.md``) keeps
the same gate machinery but changes the pre-registered defaults: the IC
horizon is configurable and defaults to the 20-day holding period,
``min_ic_observations`` rises from 10 to 40, direction flips are disabled by
default (opt-in flips additionally require both contiguous training halves
to be independently significant), and surviving factors are deduplicated by
direction-aligned daily-IC correlation on common dates, not only by the
momentum_5/reversal_5 mirror rule.  ``training_ic_v1`` stays byte-frozen:
its snapshot, config hash and decisions are unchanged so historical
artifacts remain comparable.  Overlapping multi-day forward returns make
daily IC observations serially correlated; v2 thresholds are authored for
that methodology and must not be compared numerically with v1 ICIR values.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace
from typing import Literal

from app.factors import rank_ic
from app.services.training_diagnostics import (
    DailyRankICEvidence,
    TrainingDiagnosticsPolicy,
    build_training_diagnostics,
)
from app.strategies import FactorScoreSpec
from app.strategies.inputs import StrategyFactorObservation

POLICY_VERSION = "training_ic_v1"
POLICY_VERSION_V2 = "training_ic_v2"
SUPPORTED_POLICY_VERSIONS = (POLICY_VERSION, POLICY_VERSION_V2)

_QUANT = Decimal("0.0000000001")

# Pre-registered v2 defaults. Authored from the 2026-12-28 independent
# review, not estimated from test-window returns.
_V2_DEFAULTS: dict[str, object] = {
    "ic_horizon": 20,
    "min_ic_observations": 40,
    "allow_flip_min_training_days": None,
    "flip_requires_two_segments": True,
    "max_ic_correlation": Decimal("0.7"),
}


class InsufficientTrainingFactors(ValueError):
    """The selection gate rejected this window, distinct from malformed inputs."""


@dataclass(frozen=True)
class TrainingSelectionPolicy:
    """Pre-registered selection policy; every field enters the config hash.

    ``allow_flip_min_training_days=None`` disables direction flips entirely
    (v2 default).  ``flip_requires_two_segments`` and ``max_ic_correlation``
    are v2-only knobs; setting them on v1 raises so the frozen policy can
    never silently change behavior.
    """

    strategy_id: str = POLICY_VERSION
    ic_horizon: int = 1
    min_abs_mean_rank_ic: Decimal = Decimal("0.02")
    min_abs_ic_ir: Decimal = Decimal("0.30")
    min_positive_rate: Decimal = Decimal("0.55")
    min_ic_observations: int = 10
    min_surviving_factors: int = 3
    top_k: int | None = None
    weighting: Literal["equal"] = "equal"
    allow_flip_min_training_days: int | None = 60
    flip_requires_two_segments: bool = False
    max_ic_correlation: Decimal | None = None

    def __post_init__(self) -> None:
        if self.strategy_id not in SUPPORTED_POLICY_VERSIONS:
            raise ValueError(f"unknown selection strategy: {self.strategy_id}")
        if self.strategy_id == POLICY_VERSION:
            if self.ic_horizon != 1:
                raise ValueError("training_ic_v1 supports ic_horizon=1 only")
            if self.allow_flip_min_training_days is None:
                raise ValueError("training_ic_v1 is frozen; use training_ic_v2 to disable flips")
            if self.flip_requires_two_segments or self.max_ic_correlation is not None:
                raise ValueError("training_ic_v1 is frozen; v2-only knobs are not supported")
        elif not 1 <= self.ic_horizon <= 120:
            raise ValueError("training_ic_v2 requires 1 <= ic_horizon <= 120")
        if self.weighting != "equal":
            raise ValueError("training selection supports equal weighting only")
        if self.top_k is not None and self.top_k < 1:
            raise ValueError("top_k must be >= 1 when provided")
        if self.min_ic_observations < 1:
            raise ValueError("min_ic_observations must be >= 1")
        if self.min_surviving_factors < 1:
            raise ValueError("min_surviving_factors must be >= 1")
        if (
            self.allow_flip_min_training_days is not None
            and self.allow_flip_min_training_days < 1
        ):
            raise ValueError("allow_flip_min_training_days must be >= 1 when provided")
        if self.max_ic_correlation is not None and not (
            Decimal(0) < self.max_ic_correlation <= Decimal(1)
        ):
            raise ValueError("max_ic_correlation must be in (0, 1] when provided")

    def config_hash(self, candidates: list[FactorScoreSpec]) -> str:
        """Deterministic short hash binding policy + candidate pool identity.

        Requested weights are deliberately excluded: they have no influence on
        selection, so changing them must not fork a new artifact family.
        """
        payload = {
            **self.to_snapshot(),
            "candidates": sorted(
                {
                    f"{spec.factor_name}@{spec.factor_version}:higher={spec.higher_is_better}"
                    for spec in candidates
                }
            ),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]

    def to_snapshot(self) -> dict[str, object]:
        snapshot: dict[str, object] = {
            "strategy_id": self.strategy_id,
            "deduplication": self.deduplication_rule(),
            "ic_horizon": self.ic_horizon,
            "min_abs_mean_rank_ic": str(self.min_abs_mean_rank_ic),
            "min_abs_ic_ir": str(self.min_abs_ic_ir),
            "min_positive_rate": str(self.min_positive_rate),
            "min_ic_observations": self.min_ic_observations,
            "min_surviving_factors": self.min_surviving_factors,
            "top_k": self.top_k,
            "weighting": self.weighting,
            "allow_flip_min_training_days": self.allow_flip_min_training_days,
        }
        if self.strategy_id == POLICY_VERSION_V2:
            # v1 snapshots stay byte-identical so historical config hashes
            # and artifact identities never fork.
            snapshot["flip_requires_two_segments"] = self.flip_requires_two_segments
            snapshot["max_ic_correlation"] = (
                None if self.max_ic_correlation is None else str(self.max_ic_correlation)
            )
        return snapshot

    def deduplication_rule(self) -> str:
        if self.max_ic_correlation is not None:
            return "directed_five_day_return_v1+ic_correlation_v1"
        return "directed_five_day_return_v1"


def build_training_selection_policy(
    name: str,
    *,
    min_surviving_factors: int | None = None,
    ic_horizon: int | None = None,
    min_ic_observations: int | None = None,
    allow_flip_min_training_days: int | None = None,
    max_ic_correlation: Decimal | None = None,
) -> TrainingSelectionPolicy:
    """Build a pre-registered policy. v1 accepts only ``min_surviving_factors``.

    v2 overrides default to the pre-registered values in ``_V2_DEFAULTS``;
    passing ``allow_flip_min_training_days`` opts back into flips (with the
    two-segment significance requirement still enforced).
    """
    if name == POLICY_VERSION:
        if any(
            value is not None
            for value in (
                ic_horizon, min_ic_observations,
                allow_flip_min_training_days, max_ic_correlation,
            )
        ):
            raise ValueError("training_ic_v1 is frozen; use training_ic_v2 for policy overrides")
        if min_surviving_factors is not None:
            return TrainingSelectionPolicy(min_surviving_factors=min_surviving_factors)
        return TrainingSelectionPolicy()
    if name == POLICY_VERSION_V2:
        fields = dict(_V2_DEFAULTS)
        if min_surviving_factors is not None:
            fields["min_surviving_factors"] = min_surviving_factors
        if ic_horizon is not None:
            fields["ic_horizon"] = ic_horizon
        if min_ic_observations is not None:
            fields["min_ic_observations"] = min_ic_observations
        if allow_flip_min_training_days is not None:
            fields["allow_flip_min_training_days"] = allow_flip_min_training_days
        if max_ic_correlation is not None:
            fields["max_ic_correlation"] = max_ic_correlation
        return TrainingSelectionPolicy(strategy_id=POLICY_VERSION_V2, **fields)  # type: ignore[arg-type]
    raise ValueError(
        f"unknown selection_policy {name!r}; supported: {', '.join(SUPPORTED_POLICY_VERSIONS)}"
    )


@dataclass(frozen=True)
class FactorSelectionStats:
    factor_name: str
    factor_version: str
    prior_higher_is_better: bool
    observations: int
    mean_rank_ic: Decimal | None
    ic_ir: Decimal | None
    positive_rate: Decimal | None
    decision: Literal["maintained", "flipped", "rejected"]
    direction_higher_is_better: bool | None
    reason: str | None = None

    def to_snapshot(self) -> dict[str, object]:
        return {
            "factor_name": self.factor_name,
            "factor_version": self.factor_version,
            "prior_higher_is_better": self.prior_higher_is_better,
            "observations": self.observations,
            "mean_rank_ic": (None if self.mean_rank_ic is None else str(self.mean_rank_ic)),
            "ic_ir": None if self.ic_ir is None else str(self.ic_ir),
            "positive_rate": (None if self.positive_rate is None else str(self.positive_rate)),
            "decision": self.decision,
            "direction_higher_is_better": self.direction_higher_is_better,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class TrainingSelectionResult:
    policy: TrainingSelectionPolicy
    config_hash: str
    training_start_date: object
    training_end_date: object
    training_open_dates: int
    selected_specs: list[FactorScoreSpec] = field(default_factory=list)
    stats: list[FactorSelectionStats] = field(default_factory=list)
    dropped_candidates: list[dict[str, str]] = field(default_factory=list)
    price_source: dict[str, str] = field(default_factory=dict)
    diagnostics: dict[str, object] | None = None

    def summary(self) -> dict[str, object]:
        summary = {
            "strategy_id": self.policy.strategy_id,
            "config_hash": self.config_hash,
            "training_start_date": self.training_start_date.isoformat(),
            "training_end_date": self.training_end_date.isoformat(),
            "training_open_dates": self.training_open_dates,
            "selected": [
                {
                    "factor_name": spec.factor_name,
                    "factor_version": spec.factor_version,
                    "higher_is_better": spec.higher_is_better,
                }
                for spec in self.selected_specs
            ],
            "stats": [stat.to_snapshot() for stat in self.stats],
            "dropped_candidates": list(self.dropped_candidates),
            "price_source": dict(self.price_source),
        }
        if self.diagnostics is not None:
            summary["diagnostics"] = self.diagnostics
        return summary


def _quantize(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    return value.quantize(_QUANT, rounding=ROUND_HALF_UP)


def _deduplicate_five_day_return(stats: list[FactorSelectionStats]) -> list[FactorSelectionStats]:
    """Both registered formulas and the warm backfill define reversal_5 = -momentum_5.

    Opposite selected directions therefore give the same percentile score.
    Keep the positively oriented representative, independent of candidate order.
    The other candidate retains its IC statistics and diagnostic evidence.
    """
    mirrors = {"momentum_5": "reversal_5", "reversal_5": "momentum_5"}
    positive = {
        (stat.factor_name, stat.factor_version)
        for stat in stats
        if stat.direction_higher_is_better is True
    }
    result = []
    for stat in stats:
        mirror = mirrors.get(stat.factor_name)
        if (
            mirror is not None
            and stat.direction_higher_is_better is False
            and (mirror, stat.factor_version) in positive
        ):
            stat = replace(
                stat,
                decision="rejected",
                direction_higher_is_better=None,
                reason=f"duplicate_signal_of({mirror}@{stat.factor_version})",
            )
        result.append(stat)
    return result


def select_training_factors(
    *,
    policy: TrainingSelectionPolicy,
    candidates: list[FactorScoreSpec],
    rows_by_spec: Mapping[FactorScoreSpec, Sequence[StrategyFactorObservation | SimpleNamespace]],
    qfq_closes: dict[str, dict[object, Decimal]],
    training_open_dates: list[object],
    training_start_date: object,
    training_end_date: object,
    price_source: dict[str, str] | None = None,
    diagnostics_policy: TrainingDiagnosticsPolicy | None = None,
) -> TrainingSelectionResult:
    """Score every candidate on the training window and apply the policy gate.

    ``qfq_closes`` maps symbol -> {trade_date -> close}; the IC horizon uses
    the SH calendar pairs ``(t, open(t + ic_horizon))`` inside the training
    window only.  The final ``ic_horizon`` training dates never contribute an
    observation because their forward close is unknown at selection time.
    """
    horizon = policy.ic_horizon
    if horizon < 1:
        raise ValueError("ic_horizon must be >= 1")
    if len(training_open_dates) <= horizon:
        raise ValueError(
            f"training window needs more than {horizon} open dates for RankIC{horizon}"
        )
    if len({(spec.factor_name, spec.factor_version) for spec in candidates}) != len(candidates):
        raise ValueError("training selection requires unique factor name/version candidates")
    horizon_dates = {
        training_open_dates[i]: training_open_dates[i + horizon]
        for i in range(len(training_open_dates) - horizon)
    }
    forward_returns_by_date: dict[object, dict[str, Decimal]] = {}
    for signal_date, target_date in horizon_dates.items():
        returns: dict[str, Decimal] = {}
        for symbol, closes in qfq_closes.items():
            base = closes.get(signal_date)
            target = closes.get(target_date)
            if base is None or target is None or base <= 0:
                continue
            returns[symbol] = target / base - Decimal(1)
        forward_returns_by_date[signal_date] = returns

    ics_by_spec: dict[FactorScoreSpec, list[Decimal]] = {}
    ic_dates_by_spec: dict[FactorScoreSpec, list[object]] = {}
    evidence_by_identity: dict[tuple[str, str], list[DailyRankICEvidence]] = {}
    for spec in candidates:
        rows = rows_by_spec.get(spec)
        if not rows:
            if diagnostics_policy is not None:
                evidence_by_identity[(spec.factor_name, spec.factor_version)] = [
                    DailyRankICEvidence(
                        trade_date=signal_date,
                        rank_ic=None,
                        common_symbol_count=0,
                        status="no_factor_values",
                    )
                    for signal_date in training_open_dates[:-horizon]
                    if isinstance(signal_date, date)
                ]
            continue
        values_by_date: dict[object, dict[str, Decimal]] = {}
        for row in rows:
            values_by_date.setdefault(row.trade_date, {})[row.symbol] = row.value

        daily_ics: list[Decimal] = []
        daily_ic_dates: list[object] = []
        daily_evidence: list[DailyRankICEvidence] = []
        for signal_date in training_open_dates[:-horizon]:
            factor_values = values_by_date.get(signal_date)
            forward_returns = forward_returns_by_date.get(signal_date, {})
            if not factor_values:
                if diagnostics_policy is not None and isinstance(signal_date, date):
                    daily_evidence.append(
                        DailyRankICEvidence(signal_date, None, 0, "no_factor_values")
                    )
                continue
            daily_ic = rank_ic.rank_information_coefficient(factor_values, forward_returns)
            if daily_ic is not None:
                daily_ics.append(daily_ic)
                daily_ic_dates.append(signal_date)
            if diagnostics_policy is None or not isinstance(signal_date, date):
                continue
            common_count = len(factor_values.keys() & forward_returns.keys())
            if daily_ic is not None:
                status = "recorded"
            elif not forward_returns:
                status = "missing_forward_prices"
            elif common_count < 2:
                status = "insufficient_pairs"
            else:
                status = "zero_dispersion"
            daily_evidence.append(DailyRankICEvidence(signal_date, daily_ic, common_count, status))

        if diagnostics_policy is not None:
            evidence_by_identity[(spec.factor_name, spec.factor_version)] = daily_evidence
        ics_by_spec[spec] = daily_ics
        ic_dates_by_spec[spec] = daily_ic_dates

    selection = _select_from_daily_ics(
        policy=policy, candidates=candidates, ics_by_spec=ics_by_spec,
        ic_dates_by_spec=ic_dates_by_spec,
        training_start_date=training_start_date, training_end_date=training_end_date,
        training_days=len(training_open_dates), price_source=price_source,
    )
    if diagnostics_policy is None:
        return selection
    diagnostics = build_training_diagnostics(
        policy=diagnostics_policy,
        candidates=candidates,
        eligible_dates=[day for day in training_open_dates[:-horizon] if isinstance(day, date)],
        price_dates=[day for day in training_open_dates if isinstance(day, date)],
        evidence_by_identity=evidence_by_identity,
        qfq_closes=qfq_closes,
        price_source=dict(price_source or {}),
    )
    return replace(selection, diagnostics=diagnostics)


def _select_from_daily_ics(
    *,
    policy: TrainingSelectionPolicy,
    candidates: list[FactorScoreSpec],
    ics_by_spec: dict[FactorScoreSpec, list[Decimal]],
    training_start_date: object,
    training_end_date: object,
    training_days: int,
    price_source: dict[str, str] | None = None,
    ic_dates_by_spec: Mapping[FactorScoreSpec, Sequence[object]] | None = None,
) -> TrainingSelectionResult:
    """Apply the same gates to row-based and columnar training evidence.

    ``ic_dates_by_spec`` carries the signal date of each IC observation and
    is required when ``policy.max_ic_correlation`` is set, so correlation
    deduplication only ever compares observations on common dates.
    """
    stats: list[FactorSelectionStats] = []
    dropped: list[dict[str, str]] = []
    specs_by_identity = {(s.factor_name, s.factor_version): s for s in candidates}
    if len(specs_by_identity) != len(candidates):
        raise ValueError("training selection requires unique factor name/version candidates")
    for spec in candidates:
        if spec not in ics_by_spec:
            dropped.append(
                {
                    "factor_name": spec.factor_name,
                    "factor_version": spec.factor_version,
                    "reason": "no_factor_values_in_training_window",
                }
            )
            continue
        daily_ics = ics_by_spec[spec]
        mean_ic = _quantize(rank_ic.mean(daily_ics))
        ic_ir = _quantize(
            _ratio(
                rank_ic.mean(daily_ics),
                rank_ic.standard_deviation(daily_ics),
            )
        )
        if mean_ic is None:
            direction_higher = True
        else:
            direction_higher = mean_ic > 0
        aligned_positive = [ic if direction_higher else -ic for ic in daily_ics]
        positive_rate = _quantize(
            _ratio(
                Decimal(sum(1 for ic in aligned_positive if ic > 0)),
                Decimal(len(aligned_positive)),
            )
            if aligned_positive
            else None
        )

        decision, reason = _apply_gate(
            policy=policy,
            spec=spec,
            mean_ic=mean_ic,
            ic_ir=ic_ir,
            positive_rate=positive_rate,
            observations=len(daily_ics),
            direction_higher=direction_higher,
            training_days=training_days,
            daily_ics=daily_ics,
        )
        stats.append(
            FactorSelectionStats(
                factor_name=spec.factor_name,
                factor_version=spec.factor_version,
                prior_higher_is_better=spec.higher_is_better,
                observations=len(daily_ics),
                mean_rank_ic=mean_ic,
                ic_ir=ic_ir,
                positive_rate=positive_rate,
                decision=decision,
                direction_higher_is_better=(direction_higher if decision != "rejected" else None),
                reason=reason,
            )
        )

    stats = _deduplicate_five_day_return(stats)
    survivors = [stat for stat in stats if stat.decision != "rejected"]
    survivors.sort(
        key=lambda stat: (
            -(abs(stat.ic_ir) if stat.ic_ir is not None else Decimal(0)),
            -(abs(stat.mean_rank_ic) if stat.mean_rank_ic is not None else Decimal(0)),
            stat.factor_name,
            stat.factor_version,
        )
    )
    if policy.max_ic_correlation is not None:
        stats, survivors = _deduplicate_ic_correlation(
            policy=policy,
            stats=stats,
            survivors=survivors,
            ics_by_spec=ics_by_spec,
            ic_dates_by_spec=ic_dates_by_spec,
            specs_by_identity=specs_by_identity,
        )
    if policy.top_k is not None:
        survivors = survivors[: policy.top_k]
    if len(survivors) < policy.min_surviving_factors:
        detail = "; ".join(f"{stat.factor_name}: {stat.reason or stat.decision}" for stat in stats)
        raise InsufficientTrainingFactors(
            "training window selection left fewer than "
            f"{policy.min_surviving_factors} surviving factors "
            f"({len(survivors)} survived between "
            f"{training_start_date.isoformat()} and "
            f"{training_end_date.isoformat()}): {detail}"
        )

    selected_specs: list[FactorScoreSpec] = []
    for stat in survivors:
        spec = specs_by_identity[(stat.factor_name, stat.factor_version)]
        selected_specs.append(
            FactorScoreSpec(
                factor_name=spec.factor_name,
                factor_version=spec.factor_version,
                weight=Decimal("1"),
                higher_is_better=bool(stat.direction_higher_is_better),
            )
        )
    return TrainingSelectionResult(
        policy=policy,
        config_hash=policy.config_hash(candidates),
        training_start_date=training_start_date,
        training_end_date=training_end_date,
        training_open_dates=training_days,
        selected_specs=selected_specs,
        stats=stats,
        dropped_candidates=dropped,
        price_source=dict(price_source or {}),
    )


def _ratio(numerator: Decimal | None, denominator: Decimal | None) -> Decimal | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


def _apply_gate(
    *,
    policy: TrainingSelectionPolicy,
    spec: FactorScoreSpec,
    mean_ic: Decimal | None,
    ic_ir: Decimal | None,
    positive_rate: Decimal | None,
    observations: int,
    direction_higher: bool,
    training_days: int,
    daily_ics: list[Decimal],
) -> tuple[Literal["maintained", "flipped", "rejected"], str | None]:
    if observations < policy.min_ic_observations:
        return "rejected", f"insufficient_ic_observations({observations})"
    if mean_ic is None or ic_ir is None or positive_rate is None:
        return "rejected", "insufficient_ic_dispersion"
    if abs(mean_ic) < policy.min_abs_mean_rank_ic:
        return "rejected", f"mean_rank_ic_below_threshold({mean_ic})"
    if abs(ic_ir) < policy.min_abs_ic_ir:
        return "rejected", f"ic_ir_below_threshold({ic_ir})"
    if positive_rate < policy.min_positive_rate:
        return "rejected", f"positive_rate_below_threshold({positive_rate})"
    conflicts_with_prior = direction_higher != spec.higher_is_better
    if not conflicts_with_prior:
        return "maintained", None
    if policy.allow_flip_min_training_days is None:
        return "rejected", "direction_flip_disabled"
    if training_days >= policy.allow_flip_min_training_days:
        if policy.flip_requires_two_segments:
            segment_reason = _flip_segment_rejection(daily_ics, direction_higher, policy)
            if segment_reason is not None:
                return "rejected", segment_reason
        return "flipped", None
    return (
        "rejected",
        "direction_conflicts_prior_without_sufficient_training_days",
    )


def _flip_segment_rejection(
    daily_ics: list[Decimal],
    direction_higher: bool,
    policy: TrainingSelectionPolicy,
) -> str | None:
    """Both contiguous training halves must independently support the flip.

    Each half needs at least ``min_ic_observations // 2`` observations and a
    mean IC whose sign matches the new direction with magnitude at least
    ``min_abs_mean_rank_ic``.  A flip driven by one regime half is rejected.
    """
    midpoint = len(daily_ics) // 2
    segments = (daily_ics[:midpoint], daily_ics[midpoint:])
    min_segment_observations = max(1, policy.min_ic_observations // 2)
    sign = Decimal(1) if direction_higher else Decimal(-1)
    for index, segment in enumerate(segments, start=1):
        if len(segment) < min_segment_observations:
            return f"flip_segment_{index}_insufficient_observations({len(segment)})"
        segment_mean = rank_ic.mean(segment)
        if segment_mean is None or segment_mean * sign < policy.min_abs_mean_rank_ic:
            return f"flip_segment_{index}_not_significant({_quantize(segment_mean)})"
    return None


def _deduplicate_ic_correlation(
    *,
    policy: TrainingSelectionPolicy,
    stats: list[FactorSelectionStats],
    survivors: list[FactorSelectionStats],
    ics_by_spec: dict[FactorScoreSpec, list[Decimal]],
    ic_dates_by_spec: Mapping[FactorScoreSpec, Sequence[object]] | None,
    specs_by_identity: dict[tuple[str, str], FactorScoreSpec],
) -> tuple[list[FactorSelectionStats], list[FactorSelectionStats]]:
    """Greedy correlation clustering in survivor priority order.

    Daily IC series are aligned by selected direction and compared only on
    common signal dates.  A candidate whose |rho| with an already-kept
    representative reaches ``max_ic_correlation`` is rejected as a duplicate
    signal; the representative with the stronger |ICIR| wins because the
    input is pre-sorted.  Insufficient common dates never count as dedup
    evidence — the pair is simply left independent.
    """
    threshold = policy.max_ic_correlation
    assert threshold is not None
    if ic_dates_by_spec is None:
        raise ValueError("ic correlation deduplication requires date-aligned IC evidence")
    min_common_dates = max(10, policy.min_ic_observations // 2)
    aligned_by_identity: dict[tuple[str, str], dict[object, Decimal]] = {}
    for stat in survivors:
        spec = specs_by_identity[(stat.factor_name, stat.factor_version)]
        dates = ic_dates_by_spec.get(spec)
        ics = ics_by_spec.get(spec, [])
        if dates is None or len(dates) != len(ics):
            raise ValueError("ic correlation deduplication requires date-aligned IC evidence")
        sign = Decimal(1) if stat.direction_higher_is_better else Decimal(-1)
        aligned_by_identity[(stat.factor_name, stat.factor_version)] = {
            day: ic * sign for day, ic in zip(dates, ics, strict=True)
        }
    kept: list[tuple[FactorSelectionStats, dict[object, Decimal]]] = []
    rejections: dict[tuple[str, str], FactorSelectionStats] = {}
    for stat in survivors:
        identity = (stat.factor_name, stat.factor_version)
        current = aligned_by_identity[identity]
        duplicate_of: FactorSelectionStats | None = None
        duplicate_rho: Decimal | None = None
        for other_stat, other in kept:
            common = sorted(current.keys() & other.keys())
            if len(common) < min_common_dates:
                continue
            rho = rank_ic.correlation(
                [current[day] for day in common], [other[day] for day in common]
            )
            if rho is not None and abs(rho) >= threshold:
                duplicate_of = other_stat
                duplicate_rho = rho
                break
        if duplicate_of is not None:
            rejections[identity] = replace(
                stat,
                decision="rejected",
                direction_higher_is_better=None,
                reason=(
                    f"correlated_signal_of({duplicate_of.factor_name}"
                    f"@{duplicate_of.factor_version},rho={_quantize(duplicate_rho)})"
                ),
            )
        else:
            kept.append((stat, current))
    new_stats = [
        rejections.get((stat.factor_name, stat.factor_version), stat) for stat in stats
    ]
    new_survivors = [
        stat
        for stat in survivors
        if (stat.factor_name, stat.factor_version) not in rejections
    ]
    return new_stats, new_survivors
