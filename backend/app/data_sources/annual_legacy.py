"""Reviewed directory identities for the non-strategy gap and disagreement audit.

All pins identify documents, never financial values or eligibility. The older
SZ search index sometimes shows today's name beside the historical headline.
The four SH summary titles do not follow the normal naming convention.
"""

import re
from typing import NamedTuple
from unicodedata import normalize


class OldName(NamedTuple):
    code: str
    year: int
    name: str
    article: str

    @property
    def title(self):
        return f"{self.name}:{self.year}年年度报告摘要"


RENAMED = {
    "1203223274": OldName("000584", 2016, "友利控股", "AN201703290448358529"),
    "1204378915": OldName("000613", 2017, "*ST东海A", "AN201801311084547578"),
    "1203332047": OldName("000622", 2016, "*ST恒立", "AN201704190513708046"),
    "1203344718": OldName("000780", 2016, "平庄能源", "AN201704200517942791"),
    "1203386506": OldName("000976", 2016, "春晖股份", "AN201704250530439948"),
    "1203238803": OldName("002336", 2016, "*ST人乐", "AN201703300453101030"),
    "1203087859": OldName("002359", 2016, "齐星铁塔", "AN201702160345803412"),
    "1203210606": OldName("002417", 2016, "三元达", "AN201703270442526728"),
    "1203410820": OldName("002447", 2016, "壹桥股份", "AN201704270535892020"),
    "1203241066": OldName("002464", 2016, "金利科技", "AN201703300453375919"),
    "1203416235": OldName("002473", 2016, "圣莱达", "AN201704270536706034"),
    "1203314884": OldName("002619", 2016, "巨龙管业", "AN201704170510346440"),
    "1203154297": OldName("002717", 2016, "岭南园林", "AN201703130404792386"),
    "1203211937": OldName("000595", 2016, "宝塔实业", "AN201703270442772683"),
    "1203181617": OldName("002069", 2016, "*ST獐岛", "AN201703200422127289"),
}


class Summary(NamedTuple):
    day: str
    filename: str
    title: str
    article: str
    mirror_title: str
    sha256: str

    @property
    def path(self):
        return f"/disclosure/listedinfo/announcement/c/new/{self.day}/{self.filename}.pdf"


REPORTS = {
    ("600146.SH", 2020): Summary(
        "2021-04-30", "600146_20210430_8", "年报摘要",
        "AN202104291488668425", "600146:2020年年报摘要",
        "b9a882d56207706d4ef7a4ca3bb7f29119e31680847523b2ec30df445bc941f0",
    ),
    ("600781.SH", 2020): Summary(
        "2021-04-30", "600781_20210430_1", "*ST辅仁:2020年年报报告摘要",
        "AN202104291488627866", "600781:*ST辅仁:2020年年报报告摘要",
        "8a6192e45ad2616d96503facac3715e763abaf505fdbbaeb72e4c35e835fa883",
    ),
    ("600781.SH", 2022): Summary(
        "2023-04-29", "600781_20230429_57WX", "600781辅仁药业集团制药股份有限公司2022年年报_摘要",
        "AN202304281586083672", "*ST辅仁辅仁药业集团制药股份有限公司2022年年报摘要",
        "2def8bc2b4436774c2d05d51eedaa239d1ae5250188dbbcdc19f58df9ed085dc",
    ),
    ("600077.SH", 2020): Summary(
        "2021-04-30", "600077_20210430_15",
        "宋都基业投资股份有限公司(600077)2020年年度报告_摘要.doc",
        "AN202104291488684735", "宋都基业投资股份有限公司(600077)2020年年度报告摘要",
        "99c861bf4cd424470b793a64904c04a96f40f749a2325086123bcc4ede4442cf",
    ),
}


def compact(text):
    return "".join(normalize("NFKC", text).split())


def has_name(page, name):
    """The exact historical short name must follow an explicit label on the cover."""
    prefix = r"(?:证券|股票)简称:?" + re.escape(name)
    cover = page.split("\f", 1)[0]
    return any(re.search(prefix+"$", compact(row)) for row in cover.splitlines()) or bool(
        re.search(
            prefix + r"(?=证券代码|股票代码|公告编号|公告编码|编号|[0-9]{4}年)", compact(cover),
        )
    )
