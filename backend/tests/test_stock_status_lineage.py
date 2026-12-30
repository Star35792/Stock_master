import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import duckdb
import pytest

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.stock_scenario import ExDateEvent
from app.data_sources import baostock_status as bao
from app.repositories.market import status_lineage as lineage
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research import compare_stock_status_lineage as compare
from scripts.research.stock_status_audit import StatusAudit

SYMBOL = "600519.SH"
DAYS = [date(2023, 1, 9) + timedelta(days=i) for i in range(5)]
KEY = SYMBOL, DAYS[2]
BAR = lineage.MarketQuote(
    *KEY,
    3,
    "hithink_finance_dump",
    "stock",
    "none",
    *([Decimal("10")] * 4),
    1000,
    Decimal(10000),
    Decimal(10),
    Decimal(11),
    Decimal(9),
    "normal",
    "trusted",
    False,
    False,
    1,
)


def receipt(i):
    day = DAYS[i - 1]
    payload = json.dumps(
        dict(
            thscode=SYMBOL,
            currency="CNY",
            interval="1d",
            adjusted="none",
            date_ms=(day - date(1970, 1, 1)).days * 86400000 - 28800000,
            volume=1000,
            turnover=10000,
            open_price=10,
            high_price=10,
            low_price=10,
            close_price=10,
        )
    )
    return lineage.SourceQuote(
        *BAR._replace(trade_date=day, selected_raw_id=i)[:12],
        None,
        None,
        None,
        None,
        False,
        7,
        hashlib.sha256(payload.encode()).hexdigest(),
        datetime(2026, 1, 1),
        payload,
        BAR.source_name,
        "daily_bar",
        "success",
    )


RAW = receipt(3)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"row_hash": None}, "unverified_row_hash"),
        ({"row_hash": "z" * 64}, "unverified_row_hash"),
        ({"row_hash": "f" * 64}, "mismatched_payload"),
        ({"raw_payload": "{}"}, "mismatched_payload"),
        ({"batch_status": "partial"}, "unverified_batch"),
        ({"batch_source": "other"}, "unverified_batch"),
        ({"dataset": "other"}, "unverified_batch"),
        ({"imported_at": None}, "unverified_batch"),
        ({"is_suspended": None}, "mismatched_quote"),
        ({"pre_close": Decimal(11)}, "mismatched_quote"),
        ({"symbol": "603517.SH"}, "mismatched_quote"),
        ({"amount": 9999}, "mismatched_quote"),
        ({"id": 4}, "mismatched_quote"),
        ({"limit_up": Decimal(11)}, "reported_field"),
        ({"limit_down": Decimal(9)}, "reported_field"),
        ({"special_treatment_status": "normal"}, "reported_field"),
    ],
)
def test_evidence_must_prove_the_fields_were_absent(change, reason):
    assert lineage._classify(BAR, [("a", RAW._replace(**change))]) == reason


def test_raw_deduplication_is_only_for_identical_copies_across_layers():
    classify = lineage._classify
    assert classify(BAR, []) == "no_pinned_receipt"
    assert classify(BAR, [("a", RAW), ("a", RAW)]) == "duplicate_within_layer"
    assert classify(BAR, [("a", RAW), ("b", RAW)]) == "unreported_fields"
    for changed in (RAW._replace(row_hash="b" * 64), RAW._replace(limit_up=Decimal(11))):
        assert classify(BAR, [("a", RAW), ("b", changed)]) == "ambiguous_raw_id"
    for changed in (BAR._replace(is_suspect=True), BAR._replace(source_count=2)):
        assert classify(changed, [("a", RAW)]) == "mismatched_quote"


def test_missing_physical_column_is_not_a_null_observation():
    con = Mock()
    con.execute.return_value.fetchall.return_value = [
        (f, k) for f in ("a", "b") for k in lineage.RAW_FIELDS if (f, k) != ("b", "limit_up")
    ]
    with pytest.raises(ValueError, match="lacks lineage columns"):
        lineage._physical_rows(con, {"a": "a", "b": "b"}, {3})
    con.execute.assert_called_once()


def test_mapped_lineage_uses_all_original_partitions_and_keeps_duplicate_ids(tmp_path, monkeypatch):
    folder = tmp_path / "exported/v1/raw/daily_bar"
    keys = [f"trade_year=2023/trade_month={n}/data_0.parquet" for n in (1, 2)]
    logical = {name: [123, "a" * 64] for name in keys}
    files = {(folder / name).as_posix(): values[1] for name, values in logical.items()}
    store = SimpleNamespace(warm_root=tmp_path)
    monkeypatch.setattr(lineage, "logical_files", lambda p: logical if p == folder else None)
    monkeypatch.setattr(lineage.lake_binding, "layer_scan", lambda p: "mapped")
    layers = compare._raw_layers(store, files)
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.raw;
            CREATE TABLE control.raw.import_batch AS
                SELECT 7 id, 'hithink_finance_dump' source_name,
                       'success' status, 'daily_bar' dataset;
        """)
        cols = ", ".join(f'? AS "{key}"' for key in lineage.RAW_FIELDS)
        con.execute(f"CREATE TABLE mapped AS SELECT {cols}", list(RAW[:-3]))
        seen = lineage._physical_rows(con, layers, {3})
        assert seen == {3: [("v1", RAW)]}
        assert lineage._classify(BAR, seen[3]) == "unreported_fields"
        con.execute("INSERT INTO mapped SELECT * REPLACE (DATE '2023-02-01' AS trade_date) "
                    "FROM mapped")
        # An ID repeated outside the conflict month must still block the comparison.
        seen = lineage._physical_rows(con, layers, {3})
        assert lineage._classify(BAR, seen[3]) == "duplicate_within_layer"
        with pytest.raises(ValueError, match="incomplete or misidentified"):
            lineage._physical_rows(con, {next(iter(files)): "v1"}, {3})
        con.execute("ALTER TABLE mapped DROP COLUMN limit_up")
        with pytest.raises(ValueError, match="lacks lineage columns"):
            lineage._physical_rows(con, layers, {3})


@pytest.fixture
def db(monkeypatch):
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE SCHEMA control.raw;
            CREATE SCHEMA market;
            CREATE TABLE control.raw.import_batch AS
                SELECT 1 id, 'baostock' source_name, 'success' status,
                       'baostock_status_history' dataset;
            CREATE TABLE control.raw.vendor_snapshot (
                id BIGINT,batch_id BIGINT,source_name VARCHAR,dataset VARCHAR,
                snapshot_date DATE,row_hash VARCHAR,raw_payload JSON
            );
            CREATE TABLE control.market.security_status_event (
                symbol VARCHAR,trade_date DATE,status VARCHAR,source_name VARCHAR,batch_id BIGINT
            );
        """)
        con.execute(
            """
            CREATE TABLE market.daily_bar AS SELECT ? symbol, unnest(?) AS trade_date,
                'stock' security_type, 'none' adjust_type, 10.00 AS open, 10.00 AS close,
                10.00 AS low, 10.00 AS high, 10.00 AS pre_close, 1000 volume, 10000 amount,
                NULL turnover_rate, 11.00 AS limit_up, 9.00 AS limit_down,
                false is_suspended, 'normal' special_treatment_status,
                'hithink_finance_dump' source_name,
                1 source_count, 100 quality_score, 'trusted' quality_status, false is_suspect,
                unnest([1,2,3,4,5]) selected_raw_id
        """,
            [SYMBOL, DAYS],
        )
        con.executemany(
            "INSERT INTO control.market.security_status_event VALUES (?,?,?,'baostock',1)",
            [(SYMBOL, d, "st" if d in (DAYS[2], DAYS[4]) else "normal") for d in DAYS],
        )
        data = bao.HistoryCapture(
            SYMBOL,
            DAYS[0],
            DAYS[-1],
            datetime(2026, 1, 1, tzinfo=UTC),
            bao.STATUS_FIELDS_LIST,
            [[str(d), "1", "1" if d in (DAYS[2], DAYS[4]) else "0"] for d in DAYS],
            "0",
            "",
        ).payload()
        con.execute(
            """INSERT INTO control.raw.vendor_snapshot VALUES
            (2,1,'baostock','baostock_status_history',?,?,?)""",
            [DAYS[-1], bao.digest(data), json.dumps(data)],
        )
        monkeypatch.setattr(
            lineage,
            "_physical_rows",
            lambda con, files, ids: {i: [("snapshot", receipt(i))] for i in ids},
        )
        yield con


def inspect(con):
    return lineage.audit_conflicts(con, DAYS[0], DAYS[-1], {})


def inputs(con):
    bars = WarmResearchReadRepository(con).list_daily_bars(
        start_date=DAYS[0],
        end_date=DAYS[-1],
        adjust_type="none",
        symbols=[SYMBOL],
        enrich_price_limits=False,
    )
    quotes = {(b.symbol, b.trade_date): b for b in bars}
    policy = StatusAudit(con, {SYMBOL: DAYS}, {}, Decimal(2), stored_quotes=quotes)
    return policy.with_adjacent_closes(quotes, {}, DAYS), quotes


@pytest.mark.parametrize("other", ["st", "normal"])
def test_conflicts_exclude_repeated_events_and_unsuccessful_batches(db, other):
    db.execute(
        "INSERT INTO control.market.security_status_event VALUES (?,?,?,'baostock',1)",
        [*KEY, other],
    )
    checked, report = inspect(db)
    assert set(checked) == {(SYMBOL, DAYS[4])}
    assert report["classes"] == {"ambiguous_event": 1, "unreported_fields": 1}
    db.execute("UPDATE control.raw.import_batch SET status='partial'")
    assert inspect(db)[0] == {}


def test_duplicate_or_corrupted_receipts_are_never_accepted(db):
    db.execute("INSERT INTO control.raw.vendor_snapshot FROM control.raw.vendor_snapshot")
    checked, report = inspect(db)
    assert not checked and report["classes"] == {"unverified_event_receipt": 2}
    db.execute("UPDATE control.raw.vendor_snapshot SET row_hash='unexpected'")
    with pytest.raises(ValueError, match="invalid status receipt hash"):
        inspect(db)


def test_verified_daily_receipt_must_show_the_same_status_on_the_same_date(db):
    db.execute("UPDATE control.raw.import_batch SET dataset='baostock_daily_ashare'")
    flags = [""] * len(bao.DAILY_FIELDS)
    flags[0], flags[1], flags[9], flags[11], flags[17] = str(KEY[1]), "sh.600519", "3", "1", "0"
    data = dict(
        request=dict(endpoint=bao.DAILY_ENDPOINT, date=str(KEY[1])),
        fields=bao.DAILY_FIELDS,
        error_code="0",
        rows=[flags],
        observed_at_utc="2026-01-01T00:00:00Z",
    )
    for st in ("0", "1"):
        flags[17] = st
        db.execute(
            """UPDATE control.raw.vendor_snapshot SET dataset='baostock_daily_ashare',
                   snapshot_date=?,row_hash=?,raw_payload=?""",
            [KEY[1], bao.digest(data), json.dumps(data)],
        )
        assert set(inspect(db)[0]) == ({KEY} if st == "1" else set())


def test_real_engine_moves_a_sell_but_still_blocks_the_st_buy(db):
    checked, report = inspect(db)
    assert report["classes"] == {"unreported_fields": 2}
    before, quotes = inputs(db)
    assert before.with_checked_conflicts({}, quotes, {}, DAYS) is before
    # Baseline enrichment must not leak into the stored snapshot.
    quotes[KEY].limit_up = Decimal(12)
    trial = before.with_checked_conflicts(checked, quotes, {}, DAYS)
    assert trial.bands[KEY] == ("checked_inferred_pre_close", Decimal("10.50"), Decimal("9.50"))
    assert quotes[KEY].limit_up == 12 and before.status[KEY] == "conflict"
    assert trial.evidence["reclassified"] == 2
    assert before.evidence["adjacent_sha256"] == trial.evidence["adjacent_sha256"]
    assert before.evidence["inputs_sha256"] != trial.evidence["inputs_sha256"]
    signals = [TargetWeightSignal(DAYS[i], SYMBOL, Decimal(w)) for i, w in [(0, 1), (1, 0), (3, 1)]]

    def play(policy):
        return DailyEventBacktestEngine(
            initial_cash=Decimal(100000), tradability_policy=policy
        ).run(bars=list(quotes.values()), signals=signals, execution_calendar={SYMBOL: DAYS})

    original = play(before)
    changed = play(trial)
    assert [t.trade_date for t in original.trades] == [DAYS[1], DAYS[3]]
    assert [t.trade_date for t in changed.trades] == [DAYS[1], DAYS[2]]
    assert before.conflict_activity(original)["blocked_attempts"] == {"status:conflict": 2}
    assert trial.conflict_activity(changed)["fills"] == {"sell": 1}
    assert trial.conflict_activity(changed)["blocked_attempts"] == {"status:st_buy": 1}
    assert play(before) == original
    with pytest.raises(ValueError, match="original adjacent-close"):
        trial.with_checked_conflicts(checked, quotes, {}, DAYS)


def test_normal_event_can_reverse_a_conflict_without_unlocking_the_following_day(db):
    db.execute(
        "UPDATE market.daily_bar SET special_treatment_status='ST' WHERE trade_date=?", [DAYS[1]]
    )
    db.execute("UPDATE market.daily_bar SET pre_close=NULL WHERE trade_date=?", [KEY[1]])
    checked, _ = inspect(db)
    before, quotes = inputs(db)
    previous = (SYMBOL, DAYS[1])
    trial = before.with_checked_conflicts(checked, quotes, {}, DAYS)
    assert not before.check(quotes[previous]).can_buy
    assert trial.check(quotes[previous]).can_buy
    assert trial.status[KEY] == "conflict"


def test_dump_rejects_a_different_day_or_price_even_with_its_own_hash():
    for change in (dict(date_ms=0), dict(high_price=13), dict(special_treatment_status="normal")):
        payload = json.dumps({**json.loads(RAW.raw_payload), **change})
        raw = RAW._replace(
            raw_payload=payload, row_hash=hashlib.sha256(payload.encode()).hexdigest()
        )
        assert lineage._classify(BAR, [("physical", raw)]) == "mismatched_payload"


def test_recheck_uses_only_the_immediate_prior_close_and_preserves_neighbor_bands(db):
    db.execute(
        """UPDATE market.daily_bar SET pre_close=NULL,limit_up=NULL,limit_down=NULL
                  WHERE trade_date=?""",
        [DAYS[3]],
    )
    checked, _ = inspect(db)
    before, quotes = inputs(db)
    action = ExDateEvent(Decimal(1), Decimal(0), "cash_dividend")
    trial = before.with_checked_conflicts(
        {KEY: checked[KEY]}, quotes, {DAYS[2]: {SYMBOL: action}}, DAYS
    )
    assert trial.bands[KEY] == ("checked_inferred_ex_date", Decimal("9.45"), Decimal("8.55"))
    assert trial.bands[SYMBOL, DAYS[3]][0] == "missing_reference"
    assert trial.status[SYMBOL, DAYS[4]] == "conflict"
    assert trial.check(quotes[KEY]).reason == "limits:inconsistent_open"
    quotes[SYMBOL, DAYS[1]].close = Decimal(9)
    assert before.with_checked_conflicts({KEY: checked[KEY]}, quotes, {}, DAYS) is before
    del quotes[SYMBOL, DAYS[1]]
    assert before.with_checked_conflicts({KEY: checked[KEY]}, quotes, {}, DAYS) is before


def test_reject_stale_evidence(db):
    checked, _ = inspect(db)
    before, quotes = inputs(db)
    for change in (
        dict(event_state="normal"),
        dict(event_source="another"),
        dict(event_batch=3),
        dict(quote=BAR._replace(selected_raw_id=99)),
    ):
        with pytest.raises(ValueError, match="stale conflict"):
            before.with_checked_conflicts({KEY: replace(checked[KEY], **change)}, quotes, {}, DAYS)


def test_pair_disallows_changed_status_observations(monkeypatch):
    def evaluate(*args, checked_conflicts, **kwargs):
        row = {"status_audit": {"observations_sha256": "other" if checked_conflicts else "base"}}
        return {cost: row for cost in compare.portfolios.COSTS}

    monkeypatch.setattr(compare.portfolios, "evaluate", evaluate)
    with pytest.raises(ValueError, match="unpaired status observations"):
        compare.compare_account(None, (SimpleNamespace(signals=[]), [], []), {KEY: object()})
