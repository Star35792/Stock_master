"""Reviewed Shanghai industry ETF cohort. Amounts and ratios refer to one old unit."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256

from scripts.ingest.collect_510300_research_evidence import canonical_evidence

START, END = date(2020, 4, 1), date(2026, 12, 25)
SESSIONS = 1635
CALENDAR = "6a9891a79c5450a285f43f2401dd987f3003083d65994c979aa6dd277eaf299c"
SOURCE_HASH = "2a5c9ae411fc7b7a927a60671cb9e056ffbcc52b30e17e6aff8e6911eff48b0c"
SYMBOLS = tuple(f"{c}.SH" for c in (
    "512480", "512880", "512800", "512660", "512170", "512690",
    "515030", "512980", "515880", "512400", "515220", "512200",
))
LISTINGS = {
    "512170.SH": ("20190617", "华宝中证医疗ETF"),
    "512200.SH": ("20170925", "南方中证全指房地产ETF"),
    "512400.SH": ("20170901", "南方中证申万有色金属ETF"),
    "512480.SH": ("20190612", "国联安半导体ETF"),
    "512660.SH": ("20160808", "国泰中证军工ETF"),
    "512690.SH": ("20190506", "酒ETF"),
    "512800.SH": ("20170803", "华宝中证银行ETF"),
    "512880.SH": ("20160808", "国泰中证全指证券公司ETF"),
    "512980.SH": ("20180119", "广发中证传媒ETF"),
    "515030.SH": ("20200304", "华夏中证新能源汽车ETF"),
    "515220.SH": ("20200302", "国泰中证煤炭ETF"),
    "515880.SH": ("20190906", "国泰中证全指通信设备ETF"),
}

# announcement, record, ex, payment, yuan per unit
CASH = {
    "512400.SH": (
        ("20240911", "20240913", "20240918", "20240923", "0.01"),
        ("20250910", "20250912", "20250915", "20250918", "0.015"),
        ("20260904", "20260908", "20260909", "20260914", "0.08"),
    ),
    "512690.SH": (("20211229", "20211230", "20211231", "20220106", "0.35"),),
    "515220.SH": (
        ("20211223", "20211224", "20211227", "20211230", "0.08"),
        ("20221223", "20221226", "20221227", "20221230", "0.04"),
        ("20231226", "20231227", "20231228", "20240103", "0.05"),
        ("20241219", "20241223", "20241224", "20241227", "0.045"),
        ("20251219", "20251223", "20251224", "20251229", "0.04"),
    ),
}

# announcement, record, full suspension if applicable, first post-change session, new / old
CHANGES = {
    "512480.SH": (
        ("20210317", "20210325", "20210326", "20210329", "2"),
        ("20260629", "20260702", None, "20260703", "2"),
    ),
    "512800.SH": (("20250701", "20250704", None, "20250707", "2"),),
    "512170.SH": (("20210208", "20210223", "20210224", "20210225", "3"),),
    "512690.SH": (("20210430", "20210513", "20210514", "20210517", "2"),),
    "515880.SH": (
        ("20260128", "20260202", None, "20260203", "3"),
        ("20260630", "20260703", None, "20260706", "2"),
    ),
    "515220.SH": (("20240408", "20240411", None, "20240412", "2"),),
    "512200.SH": (("20240806", "20240809", None, "20240812", "0.35806260"),),
}

# Original SSE-hosted product sheets, implementation notices and outcome reports.
PDF_SHA256 = {
    "512170_20210208_1":
        "cd16e584b42f30f51e38524843ce215344a472b5ccda4965a02639221eb75e2c",
    "512170_20210225_1":
        "73812b949e22a92e065f11185cfe0f34f6cf25fde9939a0bed2a9912f10fa27d",
    "512170_20260911_DQLH":
        "ae9a381890e9fc60247c4f0308edc06a61fa699985e15d6b7feb246040809602",
    "512200_20240806_RYUS":
        "2652246425987cfb492fd665c7ef7ea23e526f8ceed5ce30c55563751dd9a03f",
    "512200_20240812_QKLO":
        "1ccda16755d45c6bfb7ae7e18f8fbc49bfe2f23b699e7069a4e43f012e1aa825",
    "512200_20260612_OUNV":
        "7df87192d4b2c96bb6d9b314d993988c9bae4456293592c9aa500d772a60a00d",
    "512400_20240911_IDKV":
        "d32bc562172e637904bab83dfc3b34963edd30e9fac70fc5f1cabd9da9691ea0",
    "512400_20250910_RUGH":
        "47fcb2bfff3c44264bbe48dd293ed62c424cee69aebc985db844c74cea3c3a05",
    "512400_20260904_MAOK":
        "97e24ae97e7f12ebe66604606aa2515bfa0fff0d757894d73f3de154fdba354f",
    "512400_20260826_L8IY":
        "124b84aa6c6a7ae33d5b70e9db457d680e872c88d41d85ae8d5173708918c298",
    "512480_20210317_1":
        "25331b936641ce6aa14e8cc5b98f0bc6d1dfb1f8c56ac1bbf34f64084c7dbcdd",
    "512480_20210329_1":
        "b64544dc91d39328e21c153333bb576e9afcf898bce052820be8d34fd176bd71",
    "512480_20260629_CA4B":
        "3c64f7fd0cb4fe7451905f70e58f0668dfc8c21b7d5f1d96e783ca759c88297b",
    "512480_20260703_WPHJ":
        "d3653b887ddf053fbdcd07c3ccdf18a7374b79edb7784a42d78b5adcf04ab925",
    "512480_20260515_7GY6":
        "56c82948d93ed1dde7c5215656462ac9d58bf9c3b9e9f4e5e90f6940bd66029b",
    "512660_20260921_0HCF":
        "4584965d89a5d4534dce593eb261e0088ec23aec0e14f8d7fb008f08a20f96a9",
    "512690_20210430_1":
        "dfb18370b28c28524f02ada6c1b053a26068fede4c8590b9076a5e421cc7b62d",
    "512690_20210517_1":
        "5f4e97777cf30a7fe849549fcc6c195c5a83dd223b01229b27fd4c45add889f2",
    "512690_20211229_1_tw3n7sCD":
        "a72aba6ce7564b35dfd2a804281696df8f5d5c5bde05f8e4075b7e537ecf36d8",
    "512690_20260304_2X3X":
        "f60e528d492852ab0fb32ce8860bfeb07f3d625971ad1be58346538f7fbbce69",
    "512800_20250701_6LD2":
        "444eb6ae2ad948af3d8aeb65631c195dcf8405d4d2c5f20187f9498f214dca7c",
    "512800_20250707_PJ9L":
        "376d2aa07064732839ca8cdcaa8a203bf2bc49902d38a79bb3bb2984760f7292",
    "512800_20261225_NE0K":
        "5aadb977b6e9d29e2779cd2a6325da1751c405b68f9d125d88b5f41379e17aaa",
    "512880_20260921_8W5Y":
        "e3526b258a93400451d2d17ab5a2fc22b1d055cc032eaa28eaad0d6a00018868",
    "512980_20260706_4CKF":
        "703fae5e9f1a36ec96b2ae567468bc2063885e4692cf2e8cccf53de85e5223be",
    "515030_20260529_8GVO":
        "45adcf35909118bbcf51833f39a0fb1041da157c6494acba868b046d545a0deb",
    "515220_20211223_1_qM0uXEbW":
        "06f0d58019fea68af977d5ffbdbe6b9f9f16c36d50716cd95eb5c05a7babc9e7",
    "515220_20221223_YGTU":
        "7fee5510fb0e2e4b58b046fbecdfd20b9173d1d31d301df6a4ab48bb6ea96b02",
    "515220_20231226_XFT5":
        "65f257930bd21bf09541083b0a326b41a3b5ea76e6bdb811783ecae3a2e4962b",
    "515220_20240408_YF75":
        "71bb99b2a455311b0dce25883c4c16c1df64907a9456b2ffd4deea9978057685",
    "515220_20240412_5CZN":
        "5f2facca65448af2746273fd4a3af3881a13badf50c384fbd1210af8744490a9",
    "515220_20241219_H6AW":
        "32bd9b20b02700dbac8a8195616c74c080741a74840b67dd45af872d97b65206",
    "515220_20251219_B5T8":
        "ec15f2fb02463ff756710b744f7301249bb935dbed14a32e0749ff406979b90e",
    "515220_20260921_JZL3":
        "62be08889259ef87b9ebf7bb6c87fdea8361d280aac3b60d87d94c079ef4a5ce",
    "515880_20260128_CJ9L":
        "6dbf89de8a08ed48d5894807255b8ff2d7bb64c2c4dac6cfa7854ca6cc09a10f",
    "515880_20260203_8390":
        "3d9475100f63697e5c6f3fb82668f0fb84502d6cc4767d1417776561e3c717d9",
    "515880_20260630_NHF1":
        "3efba48cc0063c4905a4d00dc219ccbc02201df713dddaa20531e90d3425d455",
    "515880_20260706_PYMW":
        "10a7f8e70a7633d00882d8cba128a5db18d136dd4db1ae2244d2a6c65a90fab4",
    "515880_20260921_BSWV":
        "17777e0d38974522bdd7e04c9def2001ea45ed3a70e665a47f6ae3213bb05db7",
}


@dataclass(frozen=True, slots=True)
class Event:
    symbol: str
    announced_date: date
    record_date: date
    ex_date: date
    payment_date: date | None
    cash_per_share: Decimal
    split_ratio: Decimal
    kind: str
    rounding: str
    source_sha256: str
    plan_sha256: str


def digest(value) -> str:
    return sha256(canonical_evidence(value)).hexdigest()


def check_days(days):
    if (
        len(days) != SESSIONS or sorted(set(days)) != list(days)
        or (days[0], days[-1]) != (START, END) or digest(list(map(str, days))) != CALENDAR
    ):
        raise ValueError("inconsistent frozen Shanghai calendar")
