from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import batched
from types import MappingProxyType
from typing import Any


class StrategyInputError(ValueError):
    """Raised when strategy inputs are incomplete, duplicated, or malformed."""


class FutureStrategyDataError(StrategyInputError):
    """Raised when a strategy input contains observations after its as-of date."""


@dataclass(frozen=True, slots=True)
class StrategyFactorObservation:
    symbol: str
    trade_date: date
    value: Decimal
    factor_run_id: int | None = None


@dataclass(frozen=True)
class StrategyFactorFrame:
    """Immutable, point-in-time-bounded factor rows supplied to a strategy."""

    as_of_date: date
    rows_by_factor: Mapping[Any, tuple[StrategyFactorObservation, ...]]

    def __post_init__(self) -> None:
        normalized: dict[Any, tuple[StrategyFactorObservation, ...]] = {}
        for factor_spec, source_rows in self.rows_by_factor.items():
            seen: set[tuple[str, date]] = set()
            rows = []
            for source_row in source_rows:
                symbol = str(getattr(source_row, "symbol", "")).strip().upper()
                trade_date = getattr(source_row, "trade_date", None)
                value = getattr(source_row, "value", None)
                if not symbol:
                    raise StrategyInputError("strategy factor row symbol must not be empty")
                if not isinstance(trade_date, date):
                    raise StrategyInputError("strategy factor row trade_date must be a date")
                if trade_date > self.as_of_date:
                    raise FutureStrategyDataError(
                        "strategy factor frame contains future data: "
                        f"{symbol} {trade_date.isoformat()} > {self.as_of_date.isoformat()}"
                    )
                if not isinstance(value, Decimal):
                    raise StrategyInputError(
                        "strategy factor row value must be a Decimal"
                    )
                if not value.is_finite():
                    raise StrategyInputError(
                        f"strategy factor row value must be finite; "
                        f"{symbol} {trade_date.isoformat()} got {value}"
                    )
                key = (symbol, trade_date)
                if key in seen:
                    raise StrategyInputError(
                        "duplicate strategy factor observation: "
                        f"{symbol} {trade_date.isoformat()}"
                    )
                seen.add(key)
                if type(source_row) is StrategyFactorObservation and source_row.symbol == symbol:
                    rows.append(source_row)
                else:
                    rows.append(StrategyFactorObservation(
                        symbol, trade_date, value,
                        getattr(source_row, "factor_run_id", getattr(source_row, "run_id", None)),
                    ))
            normalized[factor_spec] = tuple(rows)
        object.__setattr__(self, "rows_by_factor", MappingProxyType(normalized))

    @classmethod
    def from_rows(
        cls,
        *,
        as_of_date: date,
        rows_by_factor: Mapping[Any, Iterable[Any]],
    ) -> StrategyFactorFrame:
        return cls(
            as_of_date=as_of_date,
            rows_by_factor={key: tuple(rows) for key, rows in rows_by_factor.items()},
        )

    def snapshot(self) -> dict[str, Any]:
        """Return a stable content digest for the exact factor observations consumed."""

        # The v1 digest is one canonical JSON array. Sort references per identity,
        # including specs that differ only by weight/direction, and encode bounded chunks.
        groups: dict[tuple[str, str], list[StrategyFactorObservation]] = defaultdict(list)
        for spec, rows in self.rows_by_factor.items():
            key = str(getattr(spec, "factor_name", "")), str(getattr(spec, "factor_version", ""))
            groups[key].extend(rows)

        digest = hashlib.sha256(b"[")
        run_ids = set()
        count = 0
        for name, version in sorted(groups):
            rows = groups.pop((name, version))
            rows.sort(key=lambda row: (row.trade_date.isoformat(), row.symbol))
            for batch in batched(rows, 1024, strict=False):
                if count:
                    digest.update(b",")
                records = [
                    {
                        "factor_name": name,
                        "factor_version": version,
                        "symbol": row.symbol,
                        "trade_date": row.trade_date.isoformat(),
                        "value": _canonical_value(row.value),
                        "factor_run_id": row.factor_run_id,
                    }
                    for row in batch
                ]
                content = json.dumps(
                    records, ensure_ascii=True, sort_keys=True, separators=(",", ":")
                )
                digest.update(content[1:-1].encode("utf-8"))
                count += len(batch)
                run_ids.update(row.factor_run_id for row in batch if row.factor_run_id is not None)
        digest.update(b"]")
        return {
            "contract_version": "strategy_factor_frame_v1",
            "as_of_date": self.as_of_date.isoformat(),
            "row_count": count,
            "factor_run_ids": sorted(run_ids),
            "sha256": digest.hexdigest(),
        }

    @property
    def observation_dates(self) -> tuple[date, ...]:
        return tuple(
            sorted(
                {
                    row.trade_date
                    for rows in self.rows_by_factor.values()
                    for row in rows
                }
            )
        )

    def for_symbols(self, symbols: set[str]) -> StrategyFactorFrame:
        return StrategyFactorFrame(
            as_of_date=self.as_of_date,
            rows_by_factor={
                spec: tuple(row for row in rows if row.symbol in symbols)
                for spec, rows in self.rows_by_factor.items()
            },
        )

    def for_date(self, as_of_date: date) -> StrategyFactorFrame:
        if as_of_date > self.as_of_date:
            raise FutureStrategyDataError(
                f"cannot build decision frame after {self.as_of_date.isoformat()}"
            )
        return StrategyFactorFrame(
            as_of_date=as_of_date,
            rows_by_factor={
                factor_spec: tuple(
                    row for row in rows if row.trade_date == as_of_date
                )
                for factor_spec, rows in self.rows_by_factor.items()
            },
        )

    def iter_dates(self, dates: Iterable[date] | None = None) -> Iterator[StrategyFactorFrame]:
        """Group requested observations once, retaining factors absent on a given day."""
        requested = None if dates is None else set(dates)
        grouped: dict[date, dict[Any, list[StrategyFactorObservation]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for spec, rows in self.rows_by_factor.items():
            for row in rows:
                if requested is None or row.trade_date in requested:
                    grouped[row.trade_date][spec].append(row)
        if requested is not None and (unknown := requested - grouped.keys()):
            raise ValueError(
                "decision dates must be factor observation dates: "
                + ", ".join(day.isoformat() for day in sorted(unknown))
            )
        for day in sorted(grouped):
            daily = grouped.pop(day)
            yield StrategyFactorFrame(
                as_of_date=day,
                rows_by_factor={spec: tuple(daily.get(spec, ())) for spec in self.rows_by_factor},
            )

    def require_exact_as_of(self) -> None:
        non_exact = sorted(
            {
                row.trade_date
                for rows in self.rows_by_factor.values()
                for row in rows
                if row.trade_date != self.as_of_date
            }
        )
        if non_exact:
            raise StrategyInputError(
                "strategy decision frame must contain only its exact as_of_date"
            )


def _canonical_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    return value
