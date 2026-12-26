from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from app.backtest import TargetWeightSignal
from app.factors.rank_ic import rank_values
from app.strategies.inputs import StrategyFactorFrame


def _require_finite_score(score: Decimal, context: str) -> None:
    if not score.is_finite():
        raise ValueError(
            f"{context} score must be finite; got {score}"
        )


class WeightingMode(StrEnum):
    """How a cross-section strategy converts scores into target weights."""

    EQUAL_WEIGHT_FULLY_INVESTED = "equal_weight_fully_invested"
    EQUAL_WEIGHT_PARTIAL = "equal_weight_partial"
    SCORE_WEIGHTED = "score_weighted"


class MinimumScorePolicy(StrEnum):
    """How much invested weight a strategy is allowed to leave as cash."""

    ALWAYS_FULLY_INVESTED = "always_fully_invested"
    HOLD_CASH_WHEN_NO_CANDIDATE = "hold_cash_when_no_candidate"


@dataclass(frozen=True)
class FactorScoreSpec:
    factor_name: str
    factor_version: str
    weight: Decimal = Decimal(1)
    higher_is_better: bool = True


@dataclass
class CrossSectionDecision:
    """One decision-date outcome that explains how a target portfolio was sized.

    Field semantics when ``decide_history`` aggregates multiple dates:

    - ``eligible_symbols``, ``scored_symbols``, ``selected_symbols``,
      ``dropped_for_coverage`` and ``below_minimum_score_count`` are per-date
      counters summed across all decision dates.
    - ``distinct_selected_symbols`` is a set-semantic count of unique symbols
      ever selected with a positive target weight across the whole period.
    - ``invested_weight``, ``coverage_threshold``, ``weighting_mode``,
      ``minimum_score_policy`` and ``signal_date`` always reflect the **latest**
      decision date.

    For a single ``decide`` call the per-date counters and the latest-date
    values describe the same day.
    """


    signal_date: date
    signals: list[TargetWeightSignal] = field(default_factory=list)
    eligible_symbols: int = 0
    scored_symbols: int = 0
    selected_symbols: int = 0
    distinct_selected_symbols: int = 0
    dropped_for_coverage: int = 0
    invested_weight: Decimal = Decimal()
    coverage_threshold: Decimal = Decimal(1)
    weighting_mode: WeightingMode = WeightingMode.EQUAL_WEIGHT_FULLY_INVESTED
    minimum_score_policy: MinimumScorePolicy = MinimumScorePolicy.ALWAYS_FULLY_INVESTED
    below_minimum_score_count: int = 0


@dataclass(frozen=True)
class _RankedSection:
    """Scores and ordering for one validated date, independent of previous targets."""

    signal_date: date
    scores: Mapping[str, Decimal]
    ranked: tuple[str, ...]
    eligible_symbols: int
    coverage_threshold: Decimal
    below_minimum_score_count: int


class CrossSectionSelectionStrategy:
    def __init__(
        self,
        *,
        top_n: int,
        allowed_security_types: set[str],
        coverage_ratio: Decimal | None = None,
        weighting_mode: WeightingMode = WeightingMode.EQUAL_WEIGHT_FULLY_INVESTED,
        minimum_score_policy: MinimumScorePolicy = MinimumScorePolicy.ALWAYS_FULLY_INVESTED,
        minimum_score: Decimal | None = None,
        invested_weight: Decimal = Decimal(1),
    ) -> None:
        if top_n <= 0:
            raise ValueError("top_n must be positive")
        if coverage_ratio is not None and not Decimal(0) < coverage_ratio <= Decimal(1):
            raise ValueError("coverage_ratio must be within (0, 1]")
        if not Decimal(0) < invested_weight <= Decimal(1):
            raise ValueError("invested_weight must be within (0, 1]")
        if (
            minimum_score_policy is MinimumScorePolicy.HOLD_CASH_WHEN_NO_CANDIDATE
            and weighting_mode is WeightingMode.EQUAL_WEIGHT_FULLY_INVESTED
            and invested_weight != Decimal(1)
        ):
            raise ValueError(
                f"{MinimumScorePolicy.HOLD_CASH_WHEN_NO_CANDIDATE} with "
                f"{WeightingMode.EQUAL_WEIGHT_FULLY_INVESTED} always invests 100%; "
                "choose another weighting mode to leave cash"
            )
        if minimum_score is not None and minimum_score < 0:
            raise ValueError(
                "minimum_score must be non-negative; a negative threshold would "
                "admit symbols whose score itself is negative"
            )
        self.top_n = top_n
        self.allowed_security_types = allowed_security_types
        self.coverage_ratio = coverage_ratio
        self.weighting_mode = weighting_mode
        self.minimum_score_policy = minimum_score_policy
        self.minimum_score = minimum_score
        self.invested_weight = invested_weight

    def generate(
        self,
        *,
        frame: StrategyFactorFrame,
        security_types: dict[str, str],
        previous_symbols: set[str] | None = None,
    ) -> list[TargetWeightSignal]:
        return self.decide(
            frame=frame,
            security_types=security_types,
            previous_symbols=previous_symbols,
        ).signals

    def decide(
        self,
        *,
        frame: StrategyFactorFrame,
        security_types: dict[str, str],
        previous_symbols: set[str] | None = None,
    ) -> CrossSectionDecision:
        ranking = self._rank_frame(frame, security_types)
        return self._decide_ranked(ranking, set(previous_symbols or ()))

    def _rank_frame(
        self, frame: StrategyFactorFrame, security_types: dict[str, str],
    ) -> _RankedSection:
        frame.require_exact_as_of()
        factor_rows = frame.rows_by_factor
        total_weight = sum((abs(spec.weight) for spec in factor_rows), Decimal())
        if total_weight == 0:
            raise ValueError("factor weights must not all be zero")
        threshold = self.coverage_ratio if self.coverage_ratio is not None else Decimal(1)
        required = Decimal(len(factor_rows)) * threshold
        scores: dict[str, Decimal] = defaultdict(Decimal)
        coverage: dict[str, int] = defaultdict(int)
        for spec, rows in factor_rows.items():
            values = {
                row.symbol: row.value for row in rows
                if security_types.get(row.symbol) in self.allowed_security_types
            }
            ranks = self._percentile_ranks(values, higher_is_better=spec.higher_is_better)
            for symbol, rank in ranks.items():
                scores[symbol] += rank * spec.weight
                coverage[symbol] += 1

        covered = {}
        below_minimum = 0
        for symbol, score in scores.items():
            if coverage[symbol] < required:
                continue
            normalized = score / total_weight
            _require_finite_score(normalized, f"normalized score for {symbol!r}")
            if self.minimum_score is not None and normalized < self.minimum_score:
                below_minimum += 1
            else:
                covered[symbol] = normalized
        ranked = sorted(covered, key=lambda symbol: (-covered[symbol], symbol))
        return _RankedSection(
            frame.as_of_date, MappingProxyType(covered), tuple(ranked),
            len(scores), threshold, below_minimum,
        )

    def generate_history(
        self,
        *,
        frame: StrategyFactorFrame,
        security_types: dict[str, str],
        decision_dates: Sequence[date] | None = None,
    ) -> list[TargetWeightSignal]:
        return self.decide_history(
            frame=frame,
            security_types=security_types,
            decision_dates=decision_dates,
        ).signals

    def decide_history(
        self,
        *,
        frame: StrategyFactorFrame,
        security_types: dict[str, str],
        decision_dates: Sequence[date] | None = None,
    ) -> CrossSectionDecision:
        """Decide on every observation date, or on the given subset only.

        ``decision_dates`` carries the rebalance calendar for non-daily
        rebalancing: the previous-selection chain then advances rebalance day
        by rebalance day, so exits land on the retained days instead of being
        emitted (and lost) on filtered-out days in between.
        """
        decisions: list[CrossSectionDecision] = []
        previous_symbols: set[str] = set()
        for daily_frame in frame.iter_dates(decision_dates):
            daily = self.decide(
                frame=daily_frame,
                security_types=security_types,
                previous_symbols=previous_symbols,
            )
            decisions.append(daily)
            previous_symbols = {
                signal.symbol
                for signal in daily.signals
                if signal.target_weight > 0
            }
        return self._aggregate(decisions, frame)

    def _decide_ranked(
        self, ranking: _RankedSection, prior_selection: set[str],
    ) -> CrossSectionDecision:
        signal_date = ranking.signal_date
        if not ranking.eligible_symbols:
            # No eligible observations means no decision, even with prior targets.
            return CrossSectionDecision(signal_date=signal_date)
        selected_symbols = self._select_ranked(ranking.ranked, prior_selection)
        weights = self._target_weights(ranking.scores, selected_symbols)
        selected_set = set(selected_symbols)
        signals = [
            TargetWeightSignal(signal_date, symbol, Decimal())
            for symbol in sorted(prior_selection - selected_set)
        ]
        signals.extend(
            TargetWeightSignal(signal_date, symbol, weights[symbol])
            for symbol in sorted(selected_symbols)
        )
        return CrossSectionDecision(
            signal_date=signal_date,
            signals=signals,
            eligible_symbols=ranking.eligible_symbols,
            scored_symbols=len(ranking.scores),
            selected_symbols=len(selected_symbols),
            distinct_selected_symbols=sum(weight > 0 for weight in weights.values()),
            dropped_for_coverage=(
                ranking.eligible_symbols - len(ranking.scores) - ranking.below_minimum_score_count
            ),
            invested_weight=sum(weights.values(), Decimal()),
            coverage_threshold=ranking.coverage_threshold,
            weighting_mode=self.weighting_mode,
            minimum_score_policy=self.minimum_score_policy,
            below_minimum_score_count=ranking.below_minimum_score_count,
        )

    def _select_ranked(self, ranked: Sequence[str], prior_selection: set[str]) -> list[str]:
        """Choose among eligible names, before sizing and explicit exit generation."""
        return list(ranked[: self.top_n])

    def _target_weights(
        self, scores: Mapping[str, Decimal], selected: list[str]
    ) -> dict[str, Decimal]:
        if not selected:
            return {}
        if self.weighting_mode is WeightingMode.EQUAL_WEIGHT_FULLY_INVESTED:
            budget = Decimal(1)
        else:
            budget = self.invested_weight
        if self.weighting_mode is WeightingMode.SCORE_WEIGHTED:
            for symbol in selected:
                _require_finite_score(
                    scores[symbol], f"score_weighted symbol {symbol!r}"
                )
            minimum = min(scores[symbol] for symbol in selected)
            if minimum < 0:
                raise ValueError(
                    "score_weighted mode cannot size a negative-score symbol: "
                    "a short position is not executable for A-share stocks; "
                    "exclude it with a higher top_n cutoff or use "
                    f"{WeightingMode.EQUAL_WEIGHT_PARTIAL} instead"
                )
            total = sum((scores[symbol] for symbol in selected), Decimal())
            if total <= 0:
                raise ValueError(
                    "score_weighted mode requires a positive summed score; "
                    f"use {WeightingMode.EQUAL_WEIGHT_PARTIAL} instead"
                )
            return {symbol: budget * scores[symbol] / total for symbol in selected}
        per_name = budget / Decimal(len(selected))
        residual = budget - per_name * Decimal(len(selected) - 1)
        return {
            symbol: (residual if index == 0 else per_name)
            for index, symbol in enumerate(selected)
        }

    @staticmethod
    def _aggregate(
        decisions: list[CrossSectionDecision], frame: StrategyFactorFrame
    ) -> CrossSectionDecision:
        signals: list[TargetWeightSignal] = []
        for decision in decisions:
            signals.extend(decision.signals)
        last = decisions[-1] if decisions else None
        return CrossSectionDecision(
            signal_date=last.signal_date if last else frame.as_of_date,
            signals=signals,
            eligible_symbols=sum(d.eligible_symbols for d in decisions),
            scored_symbols=sum(d.scored_symbols for d in decisions),
            selected_symbols=sum(d.selected_symbols for d in decisions),
            distinct_selected_symbols=len(
                {s.symbol for s in signals if s.target_weight > 0}
            ),
            dropped_for_coverage=sum(d.dropped_for_coverage for d in decisions),
            invested_weight=last.invested_weight if last else Decimal(),
            coverage_threshold=last.coverage_threshold if last else Decimal(1),
            weighting_mode=(
                last.weighting_mode
                if last
                else WeightingMode.EQUAL_WEIGHT_FULLY_INVESTED
            ),
            minimum_score_policy=(
                last.minimum_score_policy
                if last
                else MinimumScorePolicy.ALWAYS_FULLY_INVESTED
            ),
            below_minimum_score_count=sum(d.below_minimum_score_count for d in decisions),
        )

    @staticmethod
    def _percentile_ranks(
        values: dict[str, Decimal],
        *,
        higher_is_better: bool,
    ) -> dict[str, Decimal]:
        ranks = rank_values(values)
        if higher_is_better:
            return ranks
        return {symbol: Decimal(1) - rank for symbol, rank in ranks.items()}


class IndexTimingStrategy:
    def __init__(self, *, threshold: Decimal, invested_weight: Decimal = Decimal(1)) -> None:
        if invested_weight < 0 or invested_weight > 1:
            raise ValueError("invested_weight must be between 0 and 1")
        self.threshold = threshold
        self.invested_weight = invested_weight

    def generate(
        self,
        *,
        frame: StrategyFactorFrame,
        symbol: str,
    ) -> list[TargetWeightSignal]:
        frame.require_exact_as_of()
        if len(frame.rows_by_factor) != 1:
            raise ValueError("index timing strategy requires exactly one factor input")
        rows = next(iter(frame.rows_by_factor.values()))
        return [
            TargetWeightSignal(
                signal_date=row.trade_date,
                symbol=symbol,
                target_weight=(
                    self.invested_weight if row.value >= self.threshold else Decimal()
                ),
            )
            for row in rows
            if row.symbol == symbol
        ]

    def generate_history(
        self,
        *,
        frame: StrategyFactorFrame,
        symbol: str,
    ) -> list[TargetWeightSignal]:
        return [
            signal
            for daily in frame.iter_dates()
            for signal in self.generate(frame=daily, symbol=symbol)
        ]


class StockPoolStrategy(CrossSectionSelectionStrategy):
    def __init__(self, *, top_n: int, **sizing: Any) -> None:
        super().__init__(top_n=top_n, allowed_security_types={"stock"}, **sizing)


class EtfRotationStrategy(CrossSectionSelectionStrategy):
    def __init__(self, *, top_n: int = 1, **sizing: Any) -> None:
        super().__init__(top_n=top_n, allowed_security_types={"etf"}, **sizing)


class MultiFactorStrategy(CrossSectionSelectionStrategy):
    def __init__(
        self,
        *,
        top_n: int,
        allowed_security_types: set[str] | None = None,
        **sizing: Any,
    ) -> None:
        super().__init__(
            top_n=top_n,
            allowed_security_types=allowed_security_types or {"stock", "etf", "index"},
            **sizing,
        )
