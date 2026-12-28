"""Contract tests for training_ic_v2 (2026-12-28 independent review fixes).

v1 must stay byte-frozen: same snapshot keys, same config hash, same
decisions.  v2 changes the pre-registered defaults: holding-period-aligned
IC horizon, 40 minimum observations, flips disabled (opt-in flips need two
independently significant segments), and correlation clustering dedup.
"""

import hashlib
import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.training_factor_selector import (
    POLICY_VERSION,
    POLICY_VERSION_V2,
    InsufficientTrainingFactors,
    TrainingSelectionPolicy,
    _select_from_daily_ics,
    build_training_selection_policy,
    select_training_factors,
)
from app.strategies import FactorScoreSpec

OPEN_DATES = [date(2026, 1, d) for d in (2, 5, 6, 7, 8, 9, 12, 13, 14, 15, 16)]


def _closes() -> dict[str, dict[date, Decimal]]:
    closes: dict[str, dict[date, Decimal]] = {}
    for index, trade_date in enumerate(OPEN_DATES):
        closes.setdefault("A", {})[trade_date] = Decimal(100)
        closes.setdefault("B", {})[trade_date] = (Decimal("1.01") ** index) * 100
        closes.setdefault("D", {})[trade_date] = (Decimal("1.02") ** index) * 100
        closes.setdefault("C", {})[trade_date] = (Decimal("1.03") ** index) * 100
    return closes


def _rows(values_by_index: dict[int, dict[str, int]]) -> list[SimpleNamespace]:
    rows = []
    for index, trade_date in enumerate(OPEN_DATES):
        for symbol, value in values_by_index.get(index, {}).items():
            rows.append(
                SimpleNamespace(trade_date=trade_date, symbol=symbol.upper(), value=Decimal(value))
            )
    return rows


def _aligned_rows() -> list[SimpleNamespace]:
    return _rows(
        {
            index: (
                {"a": 1, "b": 2, "d": 3, "c": 4}
                if index % 2 == 0
                else {"a": 1, "b": 2, "c": 3, "d": 4}
            )
            for index in range(len(OPEN_DATES))
        }
    )


def _inverted_rows() -> list[SimpleNamespace]:
    return _rows(
        {
            index: (
                {"a": 4, "b": 3, "d": 2, "c": 1}
                if index % 2 == 0
                else {"a": 4, "b": 3, "c": 2, "d": 1}
            )
            for index in range(len(OPEN_DATES))
        }
    )


def _v2(**overrides: object) -> TrainingSelectionPolicy:
    defaults: dict[str, object] = {
        "ic_horizon": 1,
        "min_ic_observations": 5,
        "min_surviving_factors": 1,
    }
    defaults.update(overrides)
    return build_training_selection_policy(POLICY_VERSION_V2, **defaults)  # type: ignore[arg-type]


def _select(candidates, rows_by_spec, policy):
    return select_training_factors(
        policy=policy,
        candidates=candidates,
        rows_by_spec=rows_by_spec,
        qfq_closes=_closes(),
        training_open_dates=OPEN_DATES,
        training_start_date=OPEN_DATES[0],
        training_end_date=OPEN_DATES[-1],
    )


def test_v2_pre_registered_defaults() -> None:
    policy = build_training_selection_policy(POLICY_VERSION_V2)
    assert policy.ic_horizon == 20
    assert policy.min_ic_observations == 40
    assert policy.allow_flip_min_training_days is None
    assert policy.flip_requires_two_segments is True
    assert policy.max_ic_correlation == Decimal("0.7")
    snapshot = policy.to_snapshot()
    assert snapshot["deduplication"] == "directed_five_day_return_v1+ic_correlation_v1"
    assert snapshot["flip_requires_two_segments"] is True
    assert snapshot["max_ic_correlation"] == "0.7"


def test_v1_snapshot_and_config_hash_stay_frozen() -> None:
    policy = TrainingSelectionPolicy()
    candidates = [FactorScoreSpec("alpha_1", "v1-qfq")]
    legacy_payload = {
        "strategy_id": "training_ic_v1",
        "deduplication": "directed_five_day_return_v1",
        "ic_horizon": 1,
        "min_abs_mean_rank_ic": "0.02",
        "min_abs_ic_ir": "0.30",
        "min_positive_rate": "0.55",
        "min_ic_observations": 10,
        "min_surviving_factors": 3,
        "top_k": None,
        "weighting": "equal",
        "allow_flip_min_training_days": 60,
        "candidates": ["alpha_1@v1-qfq:higher=True"],
    }
    expected = hashlib.sha256(
        json.dumps(legacy_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:8]
    assert policy.config_hash(candidates) == expected
    assert set(policy.to_snapshot()) == set(legacy_payload) - {"candidates"}
    v2 = build_training_selection_policy(POLICY_VERSION_V2)
    assert v2.config_hash(candidates) != policy.config_hash(candidates)


def test_v1_rejects_v2_knobs_and_overrides() -> None:
    with pytest.raises(ValueError, match="frozen"):
        TrainingSelectionPolicy(max_ic_correlation=Decimal("0.7"))
    with pytest.raises(ValueError, match="frozen"):
        TrainingSelectionPolicy(flip_requires_two_segments=True)
    with pytest.raises(ValueError, match="frozen"):
        TrainingSelectionPolicy(allow_flip_min_training_days=None)
    with pytest.raises(ValueError, match="frozen"):
        build_training_selection_policy(POLICY_VERSION, ic_horizon=5)
    with pytest.raises(ValueError, match="unknown selection_policy"):
        build_training_selection_policy("magic_v9")


def test_v2_horizon_uses_calendar_pairs_and_trims_tail() -> None:
    spec = FactorScoreSpec("alpha_1", "v1-qfq", higher_is_better=True)
    policy = _v2(ic_horizon=3)
    result = _select([spec], {spec: _aligned_rows()}, policy)
    stat = result.stats[0]
    # 11 open dates, horizon 3: the last 3 dates cannot start a pair.
    assert stat.observations == len(OPEN_DATES) - 3
    assert stat.decision == "maintained"
    assert abs(stat.mean_rank_ic - Decimal("0.9")) < Decimal("0.000000001")


def test_v2_horizon_longer_than_window_fails_closed() -> None:
    spec = FactorScoreSpec("alpha_1", "v1-qfq")
    with pytest.raises(ValueError, match="needs more than 12 open dates"):
        _select([spec], {spec: _aligned_rows()}, _v2(ic_horizon=12))


def test_v2_default_observation_gate_rejects_short_evidence() -> None:
    spec = FactorScoreSpec("alpha_1", "v1-qfq", higher_is_better=True)
    policy = build_training_selection_policy(
        POLICY_VERSION_V2, ic_horizon=1, min_surviving_factors=1
    )
    with pytest.raises(InsufficientTrainingFactors, match="insufficient_ic_observations"):
        _select([spec], {spec: _aligned_rows()}, policy)


def test_v2_disables_direction_flip_by_default() -> None:
    conflicting = FactorScoreSpec("alpha_1", "v1-qfq", higher_is_better=True)
    aligned = FactorScoreSpec("alpha_2", "v1-qfq", higher_is_better=True)
    result = _select(
        [conflicting, aligned],
        {conflicting: _inverted_rows(), aligned: _aligned_rows()},
        _v2(),
    )
    rejected = next(s for s in result.stats if s.factor_name == "alpha_1")
    assert rejected.decision == "rejected"
    assert rejected.reason == "direction_flip_disabled"
    assert [spec.factor_name for spec in result.selected_specs] == ["alpha_2"]


def test_v2_opt_in_flip_requires_both_segments_significant() -> None:
    spec = FactorScoreSpec("alpha_1", "v1-qfq", higher_is_better=True)
    policy = _v2(allow_flip_min_training_days=10)
    # First 3 signal dates aligned (+), remaining 7 inverted (-): the full
    # window mean is negative but the first half does not support the flip.
    values = {}
    for index in range(len(OPEN_DATES)):
        if index < 3:
            values[index] = (
                {"a": 1, "b": 2, "d": 3, "c": 4}
                if index % 2 == 0
                else {"a": 1, "b": 2, "c": 3, "d": 4}
            )
        else:
            values[index] = (
                {"a": 4, "b": 3, "d": 2, "c": 1}
                if index % 2 == 0
                else {"a": 4, "b": 3, "c": 2, "d": 1}
            )
    with pytest.raises(InsufficientTrainingFactors, match="flip_segment_1_not_significant"):
        _select([spec], {spec: _rows(values)}, policy)
    # Both halves independently negative -> the flip is justified.
    flipped = _select([spec], {spec: _inverted_rows()}, policy)
    assert flipped.stats[0].decision == "flipped"
    assert flipped.selected_specs[0].higher_is_better is False


def test_v2_correlation_dedup_keeps_stronger_representative() -> None:
    first = FactorScoreSpec("alpha_1", "v1-qfq", higher_is_better=True)
    second = FactorScoreSpec("alpha_2", "v1-qfq", higher_is_better=True)
    for candidates in ([first, second], [second, first]):
        result = _select(
            candidates,
            {first: _aligned_rows(), second: _aligned_rows()},
            _v2(),
        )
        assert [spec.factor_name for spec in result.selected_specs] == ["alpha_1"]
        rejected = next(s for s in result.stats if s.factor_name == "alpha_2")
        assert rejected.decision == "rejected"
        assert rejected.reason == "correlated_signal_of(alpha_1@v1-qfq,rho=1.0000000000)"
        # IC evidence is retained for diagnostics even after dedup rejection.
        assert rejected.mean_rank_ic is not None


def test_v2_correlation_dedup_aligns_by_selected_direction() -> None:
    positive = FactorScoreSpec("alpha_1", "v1-qfq", higher_is_better=True)
    negative = FactorScoreSpec("alpha_2", "v1-qfq", higher_is_better=False)
    result = _select(
        [positive, negative],
        {positive: _aligned_rows(), negative: _inverted_rows()},
        _v2(),
    )
    # Both selected directions produce the same aligned IC series, so the
    # mirror-style redundancy is caught even without the 5-day mirror rule.
    assert [spec.factor_name for spec in result.selected_specs] == ["alpha_1"]
    rejected = next(s for s in result.stats if s.factor_name == "alpha_2")
    assert rejected.reason.startswith("correlated_signal_of(alpha_1@v1-qfq,rho=")


def test_v2_disjoint_observation_dates_are_not_dedup_evidence() -> None:
    even = FactorScoreSpec("alpha_even", "v1-qfq", higher_is_better=True)
    odd = FactorScoreSpec("alpha_odd", "v1-qfq", higher_is_better=True)

    def alternating(indices: list[int]) -> list[SimpleNamespace]:
        values = {}
        for position, index in enumerate(indices):
            values[index] = (
                {"a": 1, "b": 2, "d": 3, "c": 4}
                if position % 2 == 0
                else {"a": 1, "b": 2, "c": 3, "d": 4}
            )
        return _rows(values)

    result = _select(
        [even, odd],
        {
            even: alternating(list(range(0, len(OPEN_DATES), 2))),
            odd: alternating(list(range(1, len(OPEN_DATES), 2))),
        },
        _v2(min_surviving_factors=2),
    )
    assert len(result.selected_specs) == 2


def test_v2_correlation_dedup_requires_date_aligned_evidence() -> None:
    spec = FactorScoreSpec("alpha_1", "v1-qfq", higher_is_better=True)
    with pytest.raises(ValueError, match="date-aligned IC evidence"):
        _select_from_daily_ics(
            policy=_v2(),
            candidates=[spec],
            ics_by_spec={spec: [Decimal("0.9")] * 10},
            training_start_date=OPEN_DATES[0],
            training_end_date=OPEN_DATES[-1],
            training_days=len(OPEN_DATES),
        )


def test_v2_correlation_dedup_can_be_disabled_and_boundary_is_inclusive() -> None:
    first = FactorScoreSpec("alpha_1", "v1-qfq", higher_is_better=True)
    second = FactorScoreSpec("alpha_2", "v1-qfq", higher_is_better=True)
    rows = {first: _aligned_rows(), second: _aligned_rows()}
    # rho=1.0 still reaches an 0.99 threshold: the boundary is inclusive.
    with pytest.raises(InsufficientTrainingFactors):
        _select(
            [first, second], rows,
            _v2(max_ic_correlation=Decimal("0.99"), min_surviving_factors=2),
        )
    # Direct construction may disable correlation dedup entirely (mirror only).
    mirror_only = TrainingSelectionPolicy(
        strategy_id=POLICY_VERSION_V2,
        ic_horizon=1,
        min_ic_observations=5,
        min_surviving_factors=2,
        allow_flip_min_training_days=None,
        flip_requires_two_segments=True,
        max_ic_correlation=None,
    )
    assert mirror_only.to_snapshot()["deduplication"] == "directed_five_day_return_v1"
    result = _select([first, second], rows, mirror_only)
    assert len(result.selected_specs) == 2


def test_v2_mirror_rule_still_applies_before_correlation() -> None:
    momentum = FactorScoreSpec("momentum_5", "v1")
    reversal = FactorScoreSpec("reversal_5", "v1")
    result = _select(
        [momentum, reversal],
        {momentum: _inverted_rows(), reversal: _aligned_rows()},
        _v2(allow_flip_min_training_days=10),
    )
    rejected = next(s for s in result.stats if s.factor_name == "momentum_5")
    assert rejected.reason == "duplicate_signal_of(reversal_5@v1)"