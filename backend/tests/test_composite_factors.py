from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services import CompositeFactorService
from app.services.composite_factors import FACTOR_VERSION, _percentile_ranks
from app.strategies import FactorScoreSpec


class FakeFactorValueRepository:
    def __init__(self, rows_by_factor: dict[tuple[str, str], list[SimpleNamespace]]) -> None:
        self.rows_by_factor = rows_by_factor
        self.queries: list[dict] = []
        self.values: list[dict] = []
        self.batch_sizes: list[int] = []

    def list_for_cross_section(self, db: object, **kwargs: object) -> list[SimpleNamespace]:
        self.queries.append(kwargs)
        key = (str(kwargs["factor_name"]), str(kwargs["factor_version"]))
        return self.rows_by_factor.get(key, [])

    def upsert_values(self, db: object, rows: list[dict]) -> int:
        self.batch_sizes.append(len(rows))
        self.values.extend(rows)
        return len(rows)


class FakeDefinitionRepository:
    def __init__(self) -> None:
        self.definitions: list[SimpleNamespace] = []

    def ensure(self, db: object, **kwargs: object) -> SimpleNamespace:
        definition = SimpleNamespace(id=len(self.definitions) + 1, **kwargs)
        self.definitions.append(definition)
        return definition


class FakeRunRepository:
    def __init__(self) -> None:
        self.runs: list[SimpleNamespace] = []
        self.finished: list[dict] = []

    def create(self, db: object, **kwargs: object) -> SimpleNamespace:
        run = SimpleNamespace(id=len(self.runs) + 1, **kwargs)
        self.runs.append(run)
        return run

    def update_status(self, db: object, **kwargs: object) -> SimpleNamespace:
        self.finished.append(kwargs)
        return SimpleNamespace(**kwargs)


class FakeSecurityRepository:
    def __init__(self, security_types: dict[str, str]) -> None:
        self.security_types = security_types
        self.symbols: set[str] | None = None

    def get_security_types(self, db: object, symbols: set[str]) -> dict[str, str]:
        self.symbols = symbols
        return {
            symbol: security_type
            for symbol, security_type in self.security_types.items()
            if symbol in symbols
        }


def _row(symbol: str, trade_date: date, value: str) -> SimpleNamespace:
    return SimpleNamespace(
        symbol=symbol,
        trade_date=trade_date,
        value=Decimal(value),
    )


def test_composite_factor_service_persists_weighted_complete_scores() -> None:
    value_repository = FakeFactorValueRepository(
        {
            ("momentum", "v1"): [
                _row("A", date(2026, 7, 1), "1"),
                _row("B", date(2026, 7, 1), "2"),
                _row("C", date(2026, 7, 1), "3"),
            ],
            ("valuation", "v1"): [
                _row("A", date(2026, 7, 1), "30"),
                _row("B", date(2026, 7, 1), "20"),
                _row("C", date(2026, 7, 1), "10"),
            ],
        }
    )
    definition_repository = FakeDefinitionRepository()
    run_repository = FakeRunRepository()
    service = CompositeFactorService(
        value_repository=value_repository,
        definition_repository=definition_repository,
        run_repository=run_repository,
        security_repository=FakeSecurityRepository(
            {"A": "stock", "B": "stock", "C": "stock"}
        ),
    )

    result = service.run(
        object(),
        factor_specs=[
            FactorScoreSpec("momentum", "v1", weight=Decimal("0.6")),
            FactorScoreSpec(
                "valuation",
                "v1",
                weight=Decimal("0.4"),
                higher_is_better=False,
            ),
        ],
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 1),
        symbols=["a", "b", "c"],
        allowed_security_types={"stock"},
        code_version="abc123",
    )

    assert result.input_rows == 6
    assert result.rows_written == 3
    assert value_repository.batch_sizes == [3]
    assert result.run_id == 1
    assert result.factor_version == FACTOR_VERSION
    assert definition_repository.definitions[0].name == "decision_score"
    assert definition_repository.definitions[0].inputs == [
        "factor.momentum:v1",
        "factor.valuation:v1",
    ]
    assert run_repository.finished == [
        {"run_id": 1, "status": "success", "rows_written": 3}
    ]
    assert run_repository.runs[0].parameters["scoring_policy"] == (
        "weighted_average_rank_percentile"
    )
    values = {
        item["symbol"]: item["value"]
        for item in value_repository.values
    }
    assert values == {
        "A": Decimal("0E-10"),
        "B": Decimal("0.5000000000"),
        "C": Decimal("1.0000000000"),
    }


def test_composite_factor_average_ranks_do_not_create_symbol_order_alpha() -> None:
    values = {
        "AAA": Decimal("1"),
        "BBB": Decimal("1"),
        "CCC": Decimal("2"),
    }

    higher = _percentile_ranks(values, higher_is_better=True)
    lower = _percentile_ranks(values, higher_is_better=False)

    assert higher == {
        "AAA": Decimal("0.25"),
        "BBB": Decimal("0.25"),
        "CCC": Decimal("1"),
    }
    assert lower == {
        "AAA": Decimal("0.75"),
        "BBB": Decimal("0.75"),
        "CCC": Decimal("0"),
    }


def test_composite_factor_ranks_are_neutral_without_cross_section_dispersion() -> None:
    assert _percentile_ranks(
        {"AAA": Decimal("1"), "BBB": Decimal("1")},
        higher_is_better=True,
    ) == {"AAA": Decimal("0.5"), "BBB": Decimal("0.5")}
    assert _percentile_ranks(
        {"AAA": Decimal("1")},
        higher_is_better=False,
    ) == {"AAA": Decimal("0.5")}


def test_composite_factor_service_requires_complete_coverage_and_filters_types() -> None:
    value_repository = FakeFactorValueRepository(
        {
            ("momentum", "v1"): [
                _row("A", date(2026, 7, 1), "1"),
                _row("B", date(2026, 7, 1), "2"),
                _row("ETF", date(2026, 7, 1), "3"),
                _row("B", date(2026, 7, 2), "4"),
                _row("A", date(2026, 7, 3), "5"),
            ],
            ("quality", "v1"): [
                _row("A", date(2026, 7, 1), "2"),
                _row("ETF", date(2026, 7, 1), "3"),
                _row("A", date(2026, 7, 3), "6"),
            ],
        }
    )
    service = CompositeFactorService(
        value_repository=value_repository,
        definition_repository=FakeDefinitionRepository(),
        run_repository=FakeRunRepository(),
        security_repository=FakeSecurityRepository(
            {"A": "stock", "B": "stock", "ETF": "etf"}
        ),
    )

    result = service.run(
        object(),
        factor_specs=[
            FactorScoreSpec("momentum", "v1"),
            FactorScoreSpec("quality", "v1"),
        ],
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 3),
        allowed_security_types={"stock"},
    )

    assert result.rows_written == 2
    assert value_repository.batch_sizes == [1, 1]
    assert [(row["trade_date"], row["symbol"]) for row in value_repository.values] == [
        (date(2026, 7, 1), "A"),
        (date(2026, 7, 3), "A"),
    ]


def test_composite_factor_service_validates_inputs() -> None:
    service = CompositeFactorService(
        value_repository=FakeFactorValueRepository({}),
        definition_repository=FakeDefinitionRepository(),
        run_repository=FakeRunRepository(),
        security_repository=FakeSecurityRepository({}),
    )

    with pytest.raises(ValueError, match="start_date"):
        service.run(
            object(),
            factor_specs=[FactorScoreSpec("momentum", "v1")],
            start_date=date(2026, 7, 2),
            end_date=date(2026, 7, 1),
        )
    with pytest.raises(ValueError, match="factor_specs"):
        service.run(
            object(),
            factor_specs=[],
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 1),
        )
    with pytest.raises(ValueError, match="factor weights"):
        service.run(
            object(),
            factor_specs=[FactorScoreSpec("momentum", "v1", weight=Decimal("0"))],
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 1),
        )
    with pytest.raises(ValueError, match="duplicate factor specs"):
        service.run(
            object(),
            factor_specs=[
                FactorScoreSpec("momentum", "v1"),
                FactorScoreSpec("momentum", "v1"),
            ],
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 1),
        )
    with pytest.raises(ValueError, match="decision_score:v1 is frozen"):
        service.run(
            object(),
            factor_specs=[FactorScoreSpec("momentum", "v1")],
            factor_version="v1",
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 1),
        )
