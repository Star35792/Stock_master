"""Reviewed terms for the two Shanghai and one Shenzhen follow-up rights events."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D
from types import MappingProxyType

from scripts.ingest.main_board_rights_contract import (
    Issue,
    Notice,
    _date,
    verified_text,
)


@dataclass(frozen=True, slots=True)
class MixedIssue(Issue):
    @property
    def identity(self):
        return (
            self.symbol, self.symbol[:6], self.symbol[-2:], "CNY", "stock", self.listed, None,
            "hithink_finance",
        )


ISSUES = (
    MixedIssue(
        "601108.SH", "财通证券", date(2017, 10, 24), 36225, 20267, D("0.30000000"), D("6.800000"),
        3_589_016_653, 1_076_704_995, 1_054_713_257, date(2022, 3, 30),
        (date(2022, 3, 31), *(date(2022, 4, n) for n in (1, 6, 7, 8, 11))),
        Notice(
            "1212698781", date(2022, 3, 28), "2022-015", 12, 894_027,
            "9efe5a434f84f38a921bfb3d98250e05f1136679be045576decdb8275c01e277",
            "46bc15b5306728ee007badebc8a4f2b59fad43bca32b2612ec6575e55c7aa0dc",
        ),
        Notice(
            "1212886504", date(2022, 4, 12), "2022-024", 8, 748_456,
            "75bc8f94188a56795dc25b21dec729483978cdf2aa6f840e02efb577c8d3e304",
            "b15d66ac134b479c7d0744c236d4bd3559b02251598b9322102c3020032e57fe",
        ),
    ),
    MixedIssue(
        "601555.SH", "东吴证券", date(2011, 12, 12), 36176, 20267, D("0.30000000"), D("7.190000"),
        3_838_817_394, 1_151_645_218, 1_126_983_743, date(2021, 12, 14),
        tuple(date(2021, 12, n) for n in (15, 16, 17, 20, 21, 22)),
        Notice(
            "1211866504", date(2021, 12, 10), "2021-075", 10, 727_201,
            "afa1a0dad35e5c66d333a47aac298851377ad6b9a9ab75f863ee0825dacc3d5a",
            "7e93064773932480ffc7c3b6716af8d81926be45f58bff395635818098d10ff7",
        ),
        Notice(
            "1211991537", date(2021, 12, 23), "2021-083", 7, 643_281,
            "3cb85dc8aad6cc513eda45f264e62a034a667464240670e897d375517b9f8daa",
            "6f2faed1e2c752c6180dc82d84cbbc38e016e9f072d44085b8c11e892ebe7fda",
        ),
    ),
    MixedIssue(
        "000970.SZ", "中科三环", date(2000, 4, 20), 36197, 20218, D("0.15000000"), D("4.500000"),
        1_065_200_000, 159_780_000, 150_525_773, date(2022, 2, 15),
        tuple(date(2022, 2, n) for n in (16, 17, 18, 21, 22, 23)),
        Notice(
            "1212338416", date(2022, 2, 11), "2022-002", 11, 567_192,
            "75cb78fb9deb270a933ed1f31895cdffd845d6019d7cb29a266a483aaf74a358",
            "35e98546c7ad6671c4223bb22780c1b8ee08986508cc26b4ca5952a64783b6c5",
        ),
        Notice(
            "1212443412", date(2022, 2, 24), "2022-009", 6, 497_537,
            "494832199d91e31d800e38ea14bbcb236228896fc2c1c5821adbbbfbaab5921c",
            "5580021c81804af9c5dee50758734292fb880a509c69b81b971945a5a6f479bd",
        ),
    ),
)
ACTIONS = MappingProxyType({x.key: x.action for x in ISSUES})
SOURCE_HASH = "500e870dc531ebbac3936a467db4bfd67a48922b9a1f0830be50ae32095269f4"


def check_text(issue, notice, text):
    """Check fixed PDF terms independently of the packet hashes and vendor action."""
    sz = issue.symbol == "000970.SZ"
    tag = "R" if sz else "T"
    venue = "深圳" if sz else "上海"
    record, ex = _date(issue.record), _date(issue.result.published)
    start, end, clear = (_date(issue.suspended[i]) for i in (0, 4, 5))
    ratio = format(issue.ratio*10, "f").rstrip("0").rstrip(".")
    required = [
        f"证券代码:{issue.symbol[:6]}证券简称:{issue.name}公告编号:{notice.code}",
        f"股权登记日{record}({tag}日){venue}证券交易所",
        f"每10股配售{ratio}股", f"{issue.base:,}股为基数", f"{issue.offered:,}股",
    ]
    if issue.symbol == "601555.SH":
        required += [
            "3,880,518,908股扣除公司回购专用账户所持股份41,701,514股后的股本3,838,817,394股",
        ]
    if notice == issue.offer:
        required += [
            "配股发行公告", f"{tag}-2日{_date(notice.published)}", f"{tag}日{record}",
            f"配股价格为{issue.price:.2f}元/股", "逾期未缴款者视为自动放弃配股认购权",
            f"{tag}+1日至{tag}+5日{start}至{end}配股缴款起止日期",
            f"{start}({tag}+1日)至{clear}({tag}+6日)", "全天停牌",
            f"{tag}+6日{clear}登记公司网上清算", f"{tag}+7日{ex}",
            "发行成功的除权基准日",
        ]
    elif notice == issue.result:
        required += [
            "配股发行结果公告", f"每股人民币{issue.price:.2f}元",
            f"认购缴款结束日({end},{tag}+5日)", f"有效认购数量为{issue.subscribed:,}股",
            f"认购金额为人民币{issue.subscribed*issue.price:,.2f}元",
            f"刊登当日({ex},{tag}+7日)", "本次配股发行成功。", "发行成功的除权基准日",
            f"自{ex}{'起' if issue.symbol == '601555.SH' else '开市起'}复牌",
        ]
        if sz:
            required += ["除权价格依据实际配股比例计算,实际配股比例相当于每10股配售1.413122股"]
    else:
        raise ValueError("unexpected follow-up rights notice")
    if not all(term in text for term in required):
        raise ValueError(f"unverified follow-up rights terms for {notice.number}")


def verify(issue, notice, data):
    check_text(issue, notice, verified_text(issue, notice, data))
