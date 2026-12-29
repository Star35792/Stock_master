"""Reviewed issuer notices and A-share terms. No external or database access."""

import re
from base64 import b64decode, b64encode
from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D
from hashlib import sha256
from io import BytesIO
from types import MappingProxyType
from unicodedata import normalize

from pypdf import PdfReader

from scripts.ingest.collect_002013_exchange import digest
from scripts.ingest.collect_510300_research_evidence import canonical_evidence


@dataclass(frozen=True, slots=True)
class Notice:
    number: str
    published: date
    code: str
    pages: int
    size: int
    pdf_sha256: str
    packet_sha256: str

    @property
    def url(self):
        return f"https://static.cninfo.com.cn/finalpage/{self.published}/{self.number}.PDF"


@dataclass(frozen=True, slots=True)
class Issue:
    symbol: str
    name: str
    listed: date
    action_id: int
    status_batch: int
    ratio: D
    price: D
    base: int
    offered: int
    subscribed: int
    record: date
    suspended: tuple[date, ...]  # Five subscription sessions followed by clearing.
    offer: Notice
    result: Notice

    @property
    def key(self):
        return self.symbol, self.result.published

    @property
    def identity(self):
        return (
            self.symbol, self.symbol[:6], "SH", "CNY", "stock", self.listed, None,
            "hithink_finance",
        )

    @property
    def calendar(self):
        return tuple(
            (exchange, d, True, "derived_market_daily_bar")
            for exchange in ("SH", "SZ")
            for d in (self.offer.published, self.record, *self.suspended, self.result.published)
        )

    @property
    def statuses(self):
        return tuple(
            (self.symbol, d, "suspended" if d in self.suspended else "normal",
             "baostock", "api", self.status_batch)
            for d in (self.record, *self.suspended, self.result.published)
        )

    @property
    def action(self):
        return (
            self.action_id, *self.key, "rights_issue", D("0.000000"), D("0E-8"), None,
            self.ratio, self.price, None, "hithink_finance_dump", None, None, None,
        )


ISSUES = (
    Issue(
        "600030.SH", "中信证券", date(2003, 1, 6), 36195, 20263, D("0.15000000"), D("14.430000"),
        10_648_448_329, 1_597_267_249, 1_552_021_645, date(2022, 1, 18),
        tuple(date(2022, 1, n) for n in (19, 20, 21, 24, 25, 26)),
        Notice(
            "1212175292", date(2022, 1, 14), "临2022-004", 19, 1_280_723,
            "c9b2afe5bf4f4710a27fa98f726627cff9dc40a4a279ceca5c9a18f0143d2b1e",
            "d6a64083049aaf00602a30b0fe35ab2dfba2b0ebb4c1e3abb406e60daff56aa5",
        ),
        Notice(
            "1212286046", date(2022, 1, 27), "临2022-015", 13, 1_149_229,
            "3b654ded79b3d289496cb2ceb59c8ef7bf9c460ef06a36c1e96d88d503594f57",
            "0a23a1d447d298d836922e42976b01dedbcad4a6ad6abed07bb041c13781193a",
        ),
    ),
    Issue(
        "601916.SH", "浙商银行", date(2019, 11, 26), 42096, 20268, D("0.30000000"), D("2.020000"),
        16_714_696_778, 5_014_409_033, 4_829_739_185, date(2023, 6, 14),
        tuple(date(2023, 6, n) for n in (15, 16, 19, 20, 21, 26)),
        Notice(
            "1217034932", date(2023, 6, 12), "2023-036", 20, 1_627_974,
            "11c267873836afb1ba354429cd9288dec4c4c6f2859c4340c1268aaf559fc963",
            "4d2a1a8cbc088c25f351fac04e7526be22b9abd2ade82336edf67d9d0eebf320",
        ),
        Notice(
            "1217140784", date(2023, 6, 27), "2023-047", 15, 933_713,
            "2e8822d20c8f50284b75111ce4e8a23327d675a3d82caed398a758e958ca2e92",
            "6b940da755ae9c359c44f9bcae83b7afa874b0184f2c9def7ea3cd2ca16f9f67",
        ),
    ),
    Issue(
        "601015.SH", "陕西黑猫", date(2014, 11, 5), 35414, 20267, D("0.30000000"), D("3.530000"),
        1_629_789_473, 488_936_841, 412_708_166, date(2021, 6, 29),
        (date(2021, 6, 30), *(date(2021, 7, n) for n in (1, 2, 5, 6, 7))),
        Notice(
            "1210329564", date(2021, 6, 25), "2021-036", 9, 579_237,
            "92fa4c42579d6a6e433908f3f335117d17c73c4628d6f0edd24e3c25ccee5b0d",
            "50adcac402d2eed945ebd31e29cf05d4ecf59f799d9672bbcbf5d99a331e8914",
        ),
        Notice(
            "1210437971", date(2021, 7, 8), "2021-046", 5, 762_498,
            "62e60e9e417ac2661cfe6074e41744003c862800c6099400f70ce2ba955818cb",
            "348c5e3bbd7bb2d4a7e6e6a3a5d72b261221ef5145fde27bc560a249118b5232",
        ),
    ),
)
ACTIONS = MappingProxyType({issue.key: issue.action for issue in ISSUES})
SOURCE_HASH = "e3989721866b0b411f8ff51a6296b92af5bfe3aee1b1471e945739653d86f685"


def packet(issue, notice, body):
    if (
        not body.startswith(b"%PDF-") or len(body) != notice.size or len(body) > 1_627_974
        or sha256(body).hexdigest() != notice.pdf_sha256
    ):
        raise ValueError("unreviewed rights issue PDF")
    data = dict(
        symbol=issue.symbol, start=str(notice.published), end=str(notice.published),
        endpoint=notice.url,
        rows=[dict(
            pdf_base64=b64encode(body).decode("ascii"), bytes=len(body),
            pdf_sha256=notice.pdf_sha256,
        )],
    )
    if digest(data) != notice.packet_sha256 or len(canonical_evidence(data)) > 2_172_000:
        raise ValueError("unexpected issuer packet")
    return data


def _date(day):
    return f"{day.year}年{day.month}月{day.day}日"


def check_text(issue, notice, text):
    record, effective = _date(issue.record), _date(issue.result.published)
    start, end, clearing = (_date(issue.suspended[i]) for i in (0, 4, 5))
    ratio = format(issue.ratio*10, "f").rstrip("0").rstrip(".")
    required = [
        f"证券代码:{issue.symbol[:6]}证券简称:{issue.name}公告编号:{notice.code}",
        record, f"每10股配售{ratio}股", f"{issue.base:,}股", f"{issue.offered:,}股",
    ]
    if notice == issue.offer:
        required += [
            "配股发行公告", f"T-2日{_date(notice.published)}",
            f"配股价格为{issue.price:.2f}元/股", f"T日{record}",
            f"T+1日至T+5日{start}至{end}", f"{start}(T+1日)至{clearing}(T+6日)",
            f"全天停牌T+6日{clearing}登记公司网上清算T+7日{effective}",
            "发行成功的除权基准日",
        ]
        if not re.search("逾期未缴款者视为自动放弃(?:A股)?配股认购权", text):
            raise ValueError("no automatic lapse for unpaid rights")
    elif notice == issue.result:
        required += [
            "配股发行结果公告", f"每股人民币{issue.price:.2f}元", f"认购缴款结束日({end},T+5日)",
            f"配股有效认购数量为{issue.subscribed:,}股",
            f"认购金额为人民币{issue.price*issue.subscribed:,.2f}元",
            f"刊登当日({effective},T+7日)", "配股发行成功。", "发行成功的除权基准日",
        ]
        if not re.search(f"自{effective}.{{0,18}}复牌", text):
            raise ValueError("missing effective resumption")
    else:
        raise ValueError("unknown issuer notice")
    if not all(term in text for term in required):
        raise ValueError(f"rights terms differ from reviewed announcement {notice.number}")


def verified_text(issue, notice, data):
    try:
        encoded = data["rows"][0]["pdf_base64"]
        if not isinstance(encoded, str) or len(encoded) != 4*((notice.size+2)//3):
            raise ValueError("wrong PDF length")
        body = b64decode(encoded, validate=True)
    except (ValueError, KeyError, IndexError, TypeError) as error:
        raise ValueError("invalid archived PDF") from error
    if packet(issue, notice, body) != data or digest(data) != notice.packet_sha256:
        raise ValueError("changed rights payload")
    reader = PdfReader(BytesIO(body), strict=True)
    if reader.is_encrypted or len(reader.pages) != notice.pages:
        raise ValueError("unexpected issuer document structure")
    text = "\n".join(page.extract_text() for page in reader.pages)
    return re.sub(r"\s+", "", normalize("NFKC", text))


def verify(issue, notice, data):
    check_text(issue, notice, verified_text(issue, notice, data))
