"""Two Shenzhen implementation notices. The original plans used different ratios."""

import re
from base64 import b64decode
from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D
from io import BytesIO
from types import MappingProxyType
from unicodedata import normalize

from pypdf import PdfReader

from scripts.ingest.collect_002013_exchange import digest
from scripts.ingest.main_board_rights_contract import Notice, packet


@dataclass(frozen=True, slots=True)
class Issue:
    symbol: str
    name: str
    listed: date
    record: date
    ex: date
    cash: D
    ratio: D
    base: int
    unrestricted: int
    added: int
    action_id: int
    vendor_cash: D
    calendar_source: str
    status_batch: int
    doc: Notice

    @property
    def key(self):
        return self.symbol, self.ex

    @property
    def action(self):
        # Vendor's consolidated field; the issuer separately identifies the capital reserve.
        return (
            self.action_id, *self.key, "mixed", self.vendor_cash,
            self.ratio.quantize(D(".00000001")), None, D("0E-8"), D("0.000000"), None,
            "hithink_finance_dump", None, None, None,
        )

    @property
    def identity(self):
        return (
            self.symbol, self.symbol[:6], self.name, "SZ", "CNY", "stock", self.listed, None,
            "hithink_finance",
        )

    @property
    def days(self):
        return self.doc.published, self.record, self.ex

    @property
    def calendar(self):
        return tuple((v, d, True, self.calendar_source) for v in ("SH", "SZ") for d in self.days)

    @property
    def statuses(self):
        return tuple(
            (self.symbol, d, "normal", "baostock", "api", self.status_batch) for d in self.days
        )

    @property
    def controls_sha256(self):
        return digest([[list(map(str, row)) for row in block] for block in (
            [self.identity], self.calendar, self.statuses, [self.action],
        )])


ISSUES = (
    Issue(
        "002911.SZ", "佛燃能源", date(2017, 11, 22), date(2024, 4, 25), date(2024, 4, 26),
        D(".5998299"), D(".2999149"), 988_213_100, 959_378_438, 296_379_833, 43501, D(".599830"),
        "derived_market_daily_bar", 20253, Notice(
            "1219647925", date(2024, 4, 18), "2024-032", 4, 143_561,
            "acbf710ba6510608a78beda287497d0fc0ca4b3fa7b776d30b94d8640f17be61",
            "329f2da51506625f4b7caaed8490e911c2a563c53f1f0cd2c013d693577b7051",
        ),
    ),
    Issue(
        "003018.SZ", "金富科技", date(2020, 11, 6), date(2026, 7, 14), date(2026, 7, 15),
        D(".1985111"), D(".1985111"), 261_950_000, 237_387_500, 51_999_982, 56527, D(".198511"),
        "hithink_finance", 20254, Notice(
            "1225416175", date(2026, 7, 9), "2026-052", 4, 87_758,
            "f82cb20fa5a2058ccb1d2474bc09867312c2e98d59be226513888d945ac7bd13",
            "b1b16d42ad0c46d87add874db13cf9c4b7cd82852d30bd56079209c8d9a0bba4",
        ),
    ),
)
ACTIONS = MappingProxyType({x.key: x.action for x in ISSUES})
SOURCE_HASH = "a755abd3085a99d8e17e4dafe5546b86b8bcfa5ca72182d3001f8c6526a8d599"


def _date(d):
    return f"{d.year}年{d.month}月{d.day}日"


def check_text(x, text):
    """Match implementation terms, not the nearby original 10-for-3 or 10-for-2 proposals."""
    record, effective = _date(x.record), _date(x.ex)
    required = (
        f"以公司现有总股本{x.base:,}股为基数,向全体股东每10股派{x.cash*10:.6f}元人民币现金(含税",
        f"以资本公积金向全体股东每10股转增{x.ratio*10:.6f}股",
        "待个人转让股票时,根据其持股期限计算应纳税额",
        f"分红后总股本增至{x.base+x.added:,}股",
        f"股权登记日为:{record},除权除息日为:{effective}",
        f"截止{record}下午深圳证券交易所收市后",
        f"股于{effective}直接记入股东证券账户",
        "不足1股的部分,按小数点后尾数由大到小排序依次向股东派发1股",
        "若尾数相同时则在尾数相同者中由系统随机排序派发",
        f"委托中国结算深圳分公司代派的A股股东现金红利将于{effective}通过股东托管证券公司",
        f"无限售条件流通股的起始交易日为{effective}",
        f"{x.unrestricted:,}", f"{x.added:,}{x.base+x.added:,}",
    )
    header = f"证券代码:{x.symbol[:6]}证券简称:{x.name}公告编号:{x.doc.code}"
    if (
        not text.startswith(header) or not text.endswith(f"董事会{_date(x.doc.published)}")
        or not x.listed < x.doc.published < x.record < x.ex
        or not 0 < x.unrestricted < x.base or int(x.base*x.ratio) != x.added
        or not all(v in text.partition("二、本次实施")[2] for v in required)
    ):
        raise ValueError("unverified Shenzhen distribution terms")


def verify(x, data):
    try:
        encoded = data["rows"][0]["pdf_base64"]
        if not isinstance(encoded, str) or len(encoded) != 4*((x.doc.size+2)//3):
            raise ValueError("invalid PDF length")
        body = b64decode(encoded, validate=True)
    except (ValueError, KeyError, TypeError, IndexError) as error:
        raise ValueError("invalid archived grant PDF") from error
    if packet(x, x.doc, body) != data or digest(data) != x.doc.packet_sha256:
        raise ValueError("changed grant packet")
    pdf = PdfReader(BytesIO(body), strict=True)
    if pdf.is_encrypted or len(pdf.pages) != x.doc.pages:
        raise ValueError("unexpected issuer PDF structure")
    text = "\n".join(page.extract_text() for page in pdf.pages)
    check_text(x, re.sub(r"\s+", "", normalize("NFKC", text)))
