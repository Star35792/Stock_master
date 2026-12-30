"""Synthetic issuer layouts, independent announcement receipts and a sealed daily record."""

import re
from base64 import b64encode
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from hashlib import sha256
from types import MappingProxyType

import pytest

from scripts.ingest import (
    annual_evidence as store,
    annual_issuer as directory,
    income_reported_pairs as pairs,
)
from scripts.research.disclosed_stock_policy import Observation
from tests.test_annual_group_summary import PETRO24, SHENHUA, SINOPEC

SH, PETRO, SINO = "601088.SH", "601857.SH", "600028.SH"
KEY = SH, 2024
STAMP = datetime(2026, 12, 29, 12, 34, tzinfo=UTC)


def _shift(text, delta):
    return re.sub(r"20[0-9]{2}", lambda m: str(int(m[0]) + delta), text)


def _text(symbol, year):
    if symbol == PETRO:
        return PETRO24 if year == 2024 else _shift(PETRO24, -1).replace("二零二四", "二零二三")
    if symbol == SINO:
        if year == 2021:
            return SINOPEC
        return (
            _shift(SINOPEC, -1)
            .replace("2.3会计", "3会计")
            .replace("(1)按", "3.1按")
            .replace("850 840", "850 840\n扣除与主营业务无关的营业收入 900 800 790 12.5 700 690")
            .replace("80 (20) (21) -", "80 40 39 100.0")
            .replace("净利润/(亏损)", "净利润")
        )
    if year == 2024:
        return SHENHUA
    text = SHENHUA.replace(
        "按中国企业会计准则 55 50 600 540",
        "重述后 重述前 重述后 重述前\n按中国企业会计准则 55 50 51 600 540 530",
    )
    if year == 2022:
        text = text.replace("(%) 重述后 重述前", "重述后 重述前 (%)")
    else:
        text = text.replace("年增减\n(%) 重述后", "年增\n重述后 重述前减(%) 重述后")
        text = text.replace("年末比", "年末")
    for cells, extra in (
        ("220 200 10.0 170 160", "220 200 205 10.0 170"),
        ("66 60 10.0 50 45", "66 60 63 10.0 50"),
        ("55 50 10.0 44 43", "55 50 51 10.0 44"),
        ("45 50 (10.0) 40 35", "45 50 51 (10.0) 40"),
        ("36 40 (10.0) 30 30", "36 40 41 (10.0) 30"),
    ):
        text = text.replace(cells, extra if year == 2022 else extra + " 20")
    return _shift(text, year - 2024)


def _fixture(monkeypatch, keys=(KEY,), *, text=None):
    notices, originals, captures, pages, reads = {}, {}, {}, {}, []
    for key in keys:
        s, y = key
        batch = pairs._SCOPE[key][0]
        day = date(y + 1, 3, 26)
        req = store.Request(
            "eastmoney",
            "issuer_annual_summary",
            dict(
                symbol=s,
                fiscal_year=y,
                announced=str(day),
                exchange_id=f"notice-{batch}",
                exchange_batch=10 + batch,
            ),
            store.DOCUMENTS,
        )
        notices[key] = directory.Index(
            s, y, day, None, "matched", f"notice-{batch}", 10 + batch, (req,)
        )
        body = f"%PDF-{batch}\n%%EOF".encode()
        pages[body] = text or _text(s, y)
        captures[batch] = store.Capture(req, STAMP, b64encode(body).decode(), 1)
        result = pairs.group.parse(pages[body], s, y, announced=day)
        assert not result.prior
        originals[key] = Observation(
            s,
            y,
            day,
            batch,
            sha256(body).hexdigest(),
            *(getattr(result, k) for k in pairs.issuer.CURRENT),
            result.prior,
        )

    def bounded(ids):
        reads.append(ids)
        yield from ((i, captures[i]) for i in ids)

    monkeypatch.setattr(pairs.issuer, "_read", bounded)
    monkeypatch.setattr(pairs.issuer, "_metadata", lambda body, d: "dated")
    monkeypatch.setattr(pairs.annual, "extract", pages.__getitem__)
    return originals, notices, captures, pages, reads


def test_exactly_eight_first_editions_each_uses_its_own_comparative_column(monkeypatch):
    expected = {
        **{(SINO, y): (120, 100, 50, 100) for y in (2020, 2021)},
        **{(SH, y): (55, 50, 36, 40) for y in (2022, 2023, 2024, 2025)},
        **{(PETRO, y): (150, 80, 75, 100) for y in (2023, 2024)},
    }
    originals, notices, caps, _, reads = _fixture(monkeypatch, expected)
    got = pairs.load(MappingProxyType(originals), directory=MappingProxyType(notices))
    assert reads == [(29498, 29499, 30726, 30727, 30728, 30729, 31036, 31037)]
    assert got.keys() == expected.keys() == pairs._SCOPE.keys()
    for key, p in got.items():
        item = originals[key]
        assert (p.symbol, p.year, p.day, p.batch_id, p.sha256) == (
            *key,
            item.day,
            item.batch_id,
            item.sha256,
        )
        assert (p.profit, p.prior_profit, p.cash, p.prior_cash) == tuple(
            D(n) * 1_000_000 for n in expected[key]
        )
        assert p.profit_pages == ((2, 3) if p.symbol == SH else (2,)) and p.cash_pages == (2,)
        assert p.prior_column == (
            "single" if key == KEY else "adjusted" if key[0] == SINO else "restated"
        )
        assert p.observed_at_utc == STAMP.isoformat() and not item.prior
        assert p.request_sha256 == caps[p.batch_id].request.key
        assert p.exchange_id == notices[key].official_id and p.exchange_batch == 10 + p.batch_id


@pytest.mark.parametrize("field", pairs.issuer.CURRENT)
def test_all_four_current_amounts_must_equal_the_frozen_observation(monkeypatch, field):
    observations, notices, *_ = _fixture(monkeypatch)
    item = observations[KEY]
    observations[KEY] = replace(item, **{field: getattr(item, field) + D("0.01")})
    with pytest.raises(ValueError, match="amounts"):
        pairs.load(observations, directory=notices)


@pytest.mark.parametrize(
    "fault", ["batch", "symbol", "day", "hash", "request", "notice", "received", "foreign", "prior"]
)
def test_independent_notice_and_original_are_both_required(monkeypatch, fault):
    observations, notices, caps, _, reads = _fixture(monkeypatch)
    item = observations[KEY]
    batch = item.batch_id
    if fault == "request":
        notices[KEY] = replace(notices[KEY], files=())
    elif fault == "notice":
        notices[KEY] = replace(notices[KEY], official_id="unrelated")
    elif fault == "received":
        caps[batch] = replace(caps[batch], observed=STAMP.replace(year=2024))
    elif fault == "foreign":
        observations[SH, 2021] = observations.pop(KEY)
    else:
        changes = {
            "batch": dict(batch_id=batch + 1),
            "symbol": dict(symbol=PETRO),
            "day": dict(day=item.day.replace(day=27)),
            "hash": dict(sha256="f" * 64),
            "prior": dict(prior={2023: {pairs._PROFIT: D(1)}}),
        }
        observations[KEY] = replace(item, **changes[fault])
    with pytest.raises(ValueError):
        pairs.load(observations, directory=notices)
    if fault in {"batch", "symbol", "foreign", "prior"}:
        assert not reads


@pytest.mark.parametrize(
    "source,replacement",
    [
        ("(%) 重述后 重述前", "重述后 重述前 (%)"),
        ("按中国企业会计准则 55 50", "按中国企业会计准则 55 51"),
        ("36 40 (10.0)", "36 41 (10.0)"),
        ("币种:人民币", "币种:美元"),
    ],
)
def test_shenhua_prior_is_single_and_not_the_restated_second_prior(
    monkeypatch, source, replacement
):
    originals, notices, _, pages, _ = _fixture(monkeypatch)
    body = next(iter(pages))
    pages[body] = pages[body].replace(source, replacement)
    with pytest.raises(pairs.annual.ReportError):
        pairs.load(originals, directory=notices)


def test_keep_nonpositive_cash_for_the_eligibility_check(monkeypatch):
    text = SHENHUA.replace("36 40 (10.0)", "0 40 (100.0)")
    originals, notices, *_ = _fixture(monkeypatch, text=text)
    row = pairs.load(originals, directory=notices)[KEY]
    assert row.cash == 0 and row.prior_cash == 40_000_000
