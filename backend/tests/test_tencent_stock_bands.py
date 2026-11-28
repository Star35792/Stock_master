from base64 import b64decode
from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from http.client import IncompleteRead
from io import BytesIO

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database.session import initialize_database
from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.ingest import collect_tencent_stock_bands as capture
from scripts.ingest.collect_tencent_stock_bands import SHANGHAI, parse_bands
from scripts.research.audit_stock_valuation_coverage import _quote_rows

DAY = date(2026, 11, 30)
CODES = {"sh601166": "601166.SH"}


def _reply(
    clock: str, *, code: str = "601166", upper: str = "22.14", volume: str = "0", pe: str = "10",
) -> bytes:
    fields = ["0"] * 49
    fields[1] = "兴业银行"
    fields[2] = code
    fields[3] = "20"
    fields[4] = "20.13"
    fields[6] = volume
    fields[30] = clock
    fields[39] = pe
    fields[46] = "1.20"
    fields[47] = upper
    fields[48] = "18.12"
    return ('v_sh601166="' + "~".join(fields) + '";').encode("gb18030")


@pytest.mark.parametrize(
    ("clock", "observed", "status", "preopen"),
    [
        ("20261130141400", (14, 15), "same_session", False),
        ("20261130091400", (9, 14), "same_session", True),
        ("20261130091400", (9, 15), "same_session", False),
        ("20261127161500", (9, 14), "different_session", False),
        ("20261130091430", (9, 14), "future_vendor_timestamp", False),
    ],
)
def test_capture_uses_exact_quote_session_and_local_auction_cutoff(
    clock, observed, status, preopen,
):
    rows = parse_bands(
        _reply(clock), observed_at=datetime(2026, 11, 30, *observed, tzinfo=SHANGHAI),
        trade_date=DAY, codes=CODES,
    )
    row = rows["601166.SH"]
    assert row["status"] == status
    assert row["observed_before_auction"] is preopen
    assert row["limit_up"] == "22.14"
    assert row["reported_volume_lots"] == "0"


@pytest.mark.parametrize(
    ("content", "status"),
    [
        (_reply("20261130091400", upper="NaN"), "invalid_row"),
        (_reply("20261130091400", upper="19.90"), "invalid_row"),
        (_reply("20261130091400", code="601998"), "invalid_row"),
        (_reply("2026113009140"), "invalid_row"),
        (_reply("20261130091400") * 2, "duplicate"),
        (b"", "missing"),
    ],
)
def test_capture_rejects_invalid_quote_rows(content, status):
    rows = parse_bands(
        content, observed_at=datetime(2026, 11, 30, 9, 14, tzinfo=SHANGHAI),
        trade_date=DAY, codes=CODES,
    )
    assert rows == {"601166.SH": {"status": status}}


def test_valuation_reads_reported_loss_without_using_intraday_or_duplicate_quote():
    observed = datetime(2026, 11, 28, 13, 10, tzinfo=SHANGHAI)
    symbols = list(CODES.values())
    loss = _reply("20261127161430", volume="27", pe="-12")
    assert _quote_rows(loss, symbols, observed) == {
        "601166.SH": (Decimal("20"), Decimal("-12"), Decimal("1.20")),
    }
    assert _quote_rows(loss * 2, symbols, observed) == {}
    assert _quote_rows(_reply("20261127150000", volume="27"), symbols, observed) == {}
    assert _quote_rows(_reply("20261126161430", volume="27"), symbols, observed) == {}
    assert _quote_rows(_reply("20261127161430", volume="0"), symbols, observed) == {}
    assert _quote_rows(_reply("20261127161430", volume="27", pe="NaN"), symbols, observed) == {}


def test_raw_capture_deduplicates_and_keeps_truncated_attempt(monkeypatch):
    engine = create_engine("duckdb:///:memory:")
    initialize_database(engine)
    dispose = engine.dispose
    monkeypatch.setattr(capture, "create_engine", lambda *args: engine)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.setattr(capture, "duckdb_write_lock", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(capture.settings, "metadata_db_path", __file__)
    argv = ["--trade-date", "2026-01-05", "--symbol", "601166.SH"]
    body = _reply("20260105161500")
    monkeypatch.setattr(capture, "urlopen", lambda *args, **kwargs: BytesIO(body))
    try:
        assert capture.main(argv) == 0
        assert capture.main(argv) == 0
        assert capture.main([*argv, "--require-before-auction"]) == 1

        class Truncated(BytesIO):
            def read(self, size=-1):
                raise IncompleteRead(body[:10], len(body))

        monkeypatch.setattr(capture, "urlopen", lambda *args, **kwargs: Truncated())
        assert capture.main(argv) == 1
        with Session(engine) as db:
            batches = db.scalars(select(ImportBatch).order_by(ImportBatch.id)).all()
            snapshots = db.scalars(select(RawVendorSnapshot).order_by(RawVendorSnapshot.id)).all()
            assert len(snapshots) == 2
            assert [item.status for item in batches] == ["success", "success", "failed", "failed"]
            assert [item.request_params["snapshot_id"] for item in batches] == [
                snapshots[0].id, snapshots[0].id, snapshots[0].id, snapshots[1].id,
            ]
            assert "09:15" in batches[2].error_message
            assert [item.request_params["pit_verified"] for item in batches] == [False] * 4
            assert snapshots[0].raw_payload["body_sha256"] == sha256(body).hexdigest()
            assert b64decode(snapshots[0].raw_payload["response_base64"]) == body
            assert b64decode(snapshots[1].raw_payload["response_base64"]) == body[:10]
    finally:
        dispose()
