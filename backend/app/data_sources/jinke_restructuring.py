"""Two issuer notices for the September 2025 Jinke capitalisation. Evidence only."""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from hashlib import sha256
from unicodedata import normalize

from app.data_sources import annual_report_text, issuer_filing as pdf

SYMBOL = "000656.SZ"
ISSUER = "金科地产集团股份有限公司"
MAX_BYTES = 8_000_000


@dataclass(frozen=True, slots=True)
class Edition:
    day: str
    article: str
    number: str
    title: str
    attachment: str
    signed: str
    pages: int
    digest: str

    @property
    def url(self):
        return f"https://disc.static.szse.cn/disc/disk03/finalpage/{self.day}/{self.attachment}.PDF"


EDITIONS = {
    "plan": Edition(
        "2025-09-09", "1224645547", "2025-108",
        "关于重整计划资本公积转增股本事项实施暨风险提示的公告",
        "80feee65-2156-4304-ac61-5f8fd8442583",
        "二○二五年九月八日", 9,
        "5321bf10d2c213a64874cc23159a3f4f5a5a8de3511c2114088deb7d3ea9c052",
    ),
    "resumption": Edition(
        "2025-09-12", "1224652944", "2025-110",
        "关于不调整资本公积转增股本实施后首个交易日开盘参考价"
        "及资本公积转增股本除权事项进展暨公司股票复牌的提示性公告",
        "857cc71b-f849-4479-9bde-31e682fbb315",
        "二〇二五年九月十一日", 8,
        "22f267dc47450d0f801ec93de984349f44c1699e6ef02c62fd3d4b0a611edc8c",
    ),
}


def verify_payload(body, role):
    if role not in EDITIONS:
        raise pdf.FilingError("unexpected_notice")
    if (
        type(body) is not bytes or len(body) > MAX_BYTES or not body.startswith(b"%PDF-")
        or b"%%EOF" not in body[-1024:] or sha256(body).hexdigest() != EDITIONS[role].digest
    ):
        raise pdf.FilingError("unverified_edition")


def fetch(role):
    if role not in EDITIONS:
        raise pdf.FilingError("unexpected_notice")
    try:
        body = pdf.fetch("szse", EDITIONS[role].url)
    except pdf.FilingError as exc:
        if exc.status:
            raise pdf.FilingError(f"http_{exc.status}") from None
        raise
    verify_payload(body, role)
    return body


def _require(test, reason):
    if not test:
        raise pdf.FilingError(reason)


def _pages(body, role):
    verify_payload(body, role)
    edition = EDITIONS[role]
    pages = [
        re.sub(r"\s+", "", normalize("NFKC", text))
        for text in annual_report_text.extract(body).split("\f")
    ]
    header = f"{ISSUER}{edition.title}证券简称:*ST金科证券代码:000656公告编号:{edition.number}号"
    _require(
        len(pages) == edition.pages and all(pages) and pages[0].startswith(header)
        and pages[-1].endswith(f"{ISSUER}董事会{edition.signed}"),
        "unverified_notice",
    )
    # The generic exchange formula mentions cash dividends. The actual cash paid
    # by investors goes to the issuer. Neither is cash declared for shareholders.
    text = "".join(pages).replace("前收盘价-现金红利", "").replace("转增股份支付的现金", "")
    _require(not re.search(r"现金|税|红利|股利|股息|派息|派现|派发", text), "cash_review_required")
    return ["", *pages]  # All citations use physical, one-based PDF pages.


_SHARES = r"(0|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,3})"
_MONEY = r"((?:0|[1-9][0-9]{0,2}(?:,[0-9]{3}){0,3})\.[0-9]{2})"


def _one(text, pattern):
    rows = list(re.finditer(pattern, text))
    _require(len(rows) == 1, "missing_or_ambiguous_fact")
    return tuple(x.replace(",", "") for x in rows[0].groups())


def _integer(text, pattern):
    (value,) = _one(text, pattern)
    return int(value)


def _allocation(p, *, plan):
    buyback, base, issued, after = map(int, _one(
        p[3],
        rf"已回购股份数量{_SHARES}股后的{_SHARES}股为基数,按照每10股转增10股的比例,"
        rf"实施资本公积转增股本,预计转增{_SHARES}股。转增后公司总股本将增加至{_SHARES}股。"
        r"前述转增股票不向原股东分配,全部由管理人按照重整计划的规定进行分配和处置",
    ))
    investors = _integer(p[3] + p[4], rf"转增股票中的{_SHARES}股用于引入重整投资人")
    creditors = _integer(p[4], rf"转增股票中的{_SHARES}股用于偿付债务")
    existing = _integer(p[5], rf"向原股东分配导致流通股份?增加数为{_SHARES}股。")
    prior = _integer(p[5], rf"(?:原总股本数|转增前总股本)为{_SHARES}股,")
    _require(
        prior - buyback == base == issued and prior + issued == after
        and existing == 0 and investors + creditors == issued and min(investors, creditors) > 0,
        "allocation_mismatch",
    )
    # Confirm printed components separately from both the allocation and the fraction.
    _require(
        _integer(p[5], rf"由重整投资人受让的转增股份数为{_SHARES}股,") == investors
        and _integer(p[5], rf"抵偿公司(?:重整债务的|债务)转增股份数为{_SHARES}股,") == creditors,
        "denominator_mismatch",
    )
    cash, debt, a, b, c, average = _one(
        p[5] + p[6],
        rf"=\({_MONEY}元\+{_MONEY}元\)/\({_SHARES}股\+{_SHARES}股\+{_SHARES}股\)={_MONEY}元/股。",
    )
    _require(
        (int(a), int(b), int(c)) == (investors, creditors, existing)
        and _one(p[5], rf"转增股份支付(?:给上市公司的对价|的现金)为{_MONEY}元") == (cash,)
        and _one(p[5], rf"抵偿(?:公司)?债务的金额为{_MONEY}元") == (debt,),
        "terms_mismatch",
    )
    with localcontext() as ctx:
        ctx.prec = 36
        unit = (Decimal(cash) + Decimal(debt)) / issued
        _require(
            min(Decimal(cash), Decimal(debt)) > 0
            and unit.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal(average),
            "average_mismatch",
        )
    name = "" if plan else "金科股份"
    _require(
        f"低于或等于本次重整{name}资本公积转增股本的平均价{average}元/股,"
        "公司股权登记日次一交易日的股票开盘参考价无需调整。" in p[6],
        "missing_price_condition",
    )
    if plan:
        _require(
            f"本次资本公积转增股本将直接登记至管理人开立的{ISSUER}破产企业财产处置专用账户。"
            in p[6], "missing_planned_destination",
        )
    return dict(
        shares_before=prior, repurchased_shares=buyback, capitalization_base=base,
        issuer_new_shares=issued, shares_after=after, investor_shares=investors,
        creditor_shares=creditors, original_holder_new_shares=existing,
        investor_consideration_yuan=cash, debt_settled_yuan=debt, average_price=average,
        cash_distribution_declared=False, holder_cash_per_share=None, holder_tax_per_share=None,
    )


def _planned(p):
    _require(
        "股权登记日为2025年9月11日,转增股本上市日为2025年9月12日。" in p[2]
        and "拟向深圳证券交易所申请2025年9月11日公司股票停牌1个交易日,"
        "并于2025年9月12日复牌" in p[2],
        "wrong_proposed_schedule",
    )
    return dict(
        phase="proposed_schedule", record_date="2025-09-11", listing_date="2025-09-12",
        resume_date="2025-09-12", suspension_requested_sessions=1,
        pages=dict(identity=[1, 9], schedule=[2], allocation=[3, 4, 5],
                   destination=[6], pricing=[5, 6]),
    )


def _executed(p, terms):
    _require(
        "股权登记日(2025年9月11日)开市起停牌1个交易日,公司股票将于(2025年9月12日)"
        "开市起复牌,转增股本上市日为2025年9月12日。" in p[2]
        and "证券代码:000656)将于2025年9月12日(星期五)开市起复牌。" in p[7]
        and f"公司于2025年9月9日披露了《{EDITIONS['plan'].title}》" in p[1]
        and f"《{EDITIONS['plan'].title}》(公告编号:2025-108号)" in p[2],
        "wrong_execution_schedule",
    )
    completed, after, registered = map(int, _one(
        p[6] + p[7],
        rf"截至2025年9月11日,公司为执行《重整计划》转增的{_SHARES}股股份已全部完成转增,"
        rf"公司总股本增至{_SHARES}股。上述{_SHARES}股股份已全部登记至公司管理人开立的"
        rf"{ISSUER}破产企业财产处置专用账户,后续将由法院根据申请另行划转至金科股份的债权人和重整投资人证券账户。",
    ))
    _require(
        completed == registered == terms["issuer_new_shares"] and after == terms["shares_after"]
        and f"转增的{registered:,}股股份已全部登记至管理人开立的{ISSUER}"
        f"破产企业财产处置专用账户。至此,公司总股本将增至{after:,}股。" in p[1] + p[2],
        "registration_mismatch",
    )
    close, average = _one(
        p[7],
        rf"股权登记日\(2025年9月11日\)公司股票停牌,股权登记日公司股票收盘价为股权登记日前一交易日"
        rf"\(2025年9月10日\)公司股票收盘价,即{_MONEY}元/股,该收盘价小于本次资本公积转增股本的"
        rf"平均价格{_MONEY}元/股,公司股权登记日次一交易日\(2025年9月12\)的股票开盘参考价无需调整。",
    )
    _require(
        average == terms["average_price"] and 0 < Decimal(close) < Decimal(average)
        and f"股权登记日前一交易日(2025年9月10日)公司股票收盘价{close}元/股," in p[1]
        and f"本次重整资本公积转增股本的平均价为{average}元/股。" in p[1]
        and "首个交易日开盘的股票开盘参考价无需调整。" in p[1]
        and f"股权登记日前一交易日(2025年9月10日)公司股票收盘价{close}元/股," in p[6],
        "reference_price_mismatch",
    )
    return dict(
        phase="registration_confirmed_resumption_notice", record_date="2025-09-11",
        listing_date="2025-09-12", resume_date="2025-09-12", record_suspended=True,
        suspended_sessions=1, resume_at_open=True, manager_registered_shares=registered,
        prior_trade_date="2025-09-10", prior_close=close, reference_adjusted=False,
        reference_price=close, reference_price_basis="unchanged_prior_close", actual_open=None,
        pages=dict(identity=[1, 8], schedule=[1, 2, 7], allocation=[3, 4, 5],
                   destination=[1, 2, 6, 7], pricing=[1, 5, 6, 7]),
    )


def verify(plan: bytes, resumption: bytes) -> dict:
    """Separate ex-ante terms from confirmation. No grant, price series or tax calculation."""
    before = _pages(plan, "plan")
    after = _pages(resumption, "resumption")
    proposal = _allocation(before, plan=True)
    confirmed = _allocation(after, plan=False)
    _require(proposal == confirmed, "changed_restructuring_terms")
    return dict(
        plan=dict(**proposal, **_planned(before)),
        execution=dict(**confirmed, **_executed(after, confirmed)),
    )
