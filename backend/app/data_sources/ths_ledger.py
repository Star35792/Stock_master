"""同花顺投资账本（TZZB）MCP 数据源适配器。

投资账本是**用户自己手工/扫码记账的账本**，不是券商直连：它不提供委托通道，
也不产生订单。本适配器只读它的账户、资金流水与持仓快照，用于把账本里的真实
持仓搬进本平台的持仓账本做跟踪。

权威口径（2026-11-30 实测结论）：

- ``queryMoneyHistory`` 的资金流水可以精确重放出当前持仓，与
  ``queryDayProfitSummary`` 的标的集合完全吻合；
- ``queryStockPosition`` 同期返回空持仓（``holdings: []``、``positionMarketValue=0``），
  只能作为交叉校验，不能当作唯一事实源。

因此本模块把两者都暴露出来，由同步服务决定谁是权威。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.config.settings import settings
from app.data_sources.mcp_client import (
    OAuthTokenStore,
    StreamableHttpMcpClient,
)

SOURCE_NAME = "ths_ledger"
SOURCE_TYPE = "mcp"

QUANT_SCALE = 10000
COST_QUANTUM = Decimal("0.0001")

#: 同花顺返回裸代码，需要补交易所后缀。按前缀长度从长到短匹配，
#: 未命中直接报错而不是猜——猜错的符号会静默变成另一只证券的持仓。
_EXCHANGE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("920", "BJ"),
    ("900", "SH"),
    ("600", "SH"),
    ("601", "SH"),
    ("603", "SH"),
    ("605", "SH"),
    ("688", "SH"),
    ("689", "SH"),
    ("110", "SH"),
    ("111", "SH"),
    ("113", "SH"),
    ("118", "SH"),
    ("132", "SH"),
    ("204", "SH"),
    ("000", "SZ"),
    ("001", "SZ"),
    ("002", "SZ"),
    ("003", "SZ"),
    ("004", "SZ"),
    ("300", "SZ"),
    ("301", "SZ"),
    ("302", "SZ"),
    ("131", "SZ"),
    ("200", "SZ"),
    ("43", "BJ"),
    ("83", "BJ"),
    ("87", "BJ"),
    ("88", "BJ"),
    ("12", "SZ"),
    ("13", "SZ"),
    ("15", "SZ"),
    ("16", "SZ"),
    ("18", "SZ"),
    ("19", "SZ"),
    ("5", "SH"),
    ("6", "SH"),
)

#: 资金流水里可以直接映射成账本流水的操作名。
#: ``转入`` 是份额折算或转托管流入：只增加数量、不带成本。
TRADE_SIDES = {"买入": "buy", "卖出": "sell", "转入": "transfer_in"}


class ThsLedgerError(RuntimeError):
    """同花顺账本数据源错误。"""


class UnresolvedSymbol(ThsLedgerError):
    """裸代码无法确定交易所，拒绝猜测。"""


def resolve_symbol(raw_code: str) -> str:
    """把同花顺的裸代码归一成 ``NNNNNN.XX``。"""

    code = (raw_code or "").strip().upper()
    if not code:
        raise UnresolvedSymbol("空证券代码")
    if "." in code:
        return code
    if len(code) != 6 or not code.isdigit():
        raise UnresolvedSymbol(f"无法识别的证券代码：{raw_code}")
    for prefix, exchange in _EXCHANGE_PREFIXES:
        if code.startswith(prefix):
            return f"{code}.{exchange}"
    raise UnresolvedSymbol(f"未知交易所前缀，拒绝猜测：{raw_code}")


def to_quants(value: Any) -> int:
    """把来源金额/价格转成 0.0001 最小单位的整数。

    源精度就是 4 位小数，多出来的位按四舍五入收敛，而不是报错丢整行。
    """

    if value in (None, ""):
        return 0
    try:
        amount = Decimal(str(value))
    except Exception as exc:  # noqa: BLE001 - 源字段任何异常值都按解析失败处理
        raise ThsLedgerError(f"无法解析金额：{value!r}") from exc
    quantized = (amount * QUANT_SCALE).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(quantized)


@dataclass(frozen=True)
class ThsLedgerAccount:
    account_id: str
    name: str
    #: 同花顺要求把该 ID 传给哪个工具参数（fundKey / rzrqFundKey / manualId ...）
    param: str
    group: str
    last_sync_time: str | None = None


@dataclass(frozen=True)
class ThsLedgerTrade:
    account_id: str
    trade_date: date
    op_name: str
    side: str
    symbol: str
    security_name: str
    quantity: int
    price_quants: int
    amount_quants: int
    fee_quants: int
    fingerprint: str
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ThsLedgerPositionRow:
    account_id: str
    symbol: str
    security_name: str | None
    quantity: int
    average_cost_quants: int
    reported_market_value_quants: int


@dataclass(frozen=True)
class ThsLedgerAccountSnapshot:
    account_id: str
    available_funds_quants: int
    reported_market_value_quants: int
    total_asset_quants: int
    total_liability_quants: int
    positions: tuple[ThsLedgerPositionRow, ...] = ()
    #: ``ok`` / ``empty``（接口返回 0 持仓）/ ``unparsed``（结构不认识）
    status: str = "ok"
    unparsed_rows: int = 0
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ThsLedgerMoneyHistory:
    """单个账户的流水结果：归一化流水 + 被忽略的操作计数 + 原始分页。"""

    account_id: str
    trades: tuple[ThsLedgerTrade, ...]
    ignored_ops: dict[str, int] = field(default_factory=dict)
    raw_pages: tuple[dict[str, Any], ...] = ()


def _trade_fingerprint(account_id: str, row: dict[str, Any]) -> str:
    """流水没有唯一成交编号，用经济要素 + 序号做弱去重键。

    同一天同标的同方向同价同量可能真有重复成交，因此把该组合在本次结果里
    的出现序号一起纳入指纹，避免把两笔真实成交压成一条。
    """

    payload = json.dumps(
        [
            account_id,
            row.get("entryDate"),
            row.get("opName"),
            row.get("stockCode"),
            row.get("entryCount"),
            row.get("entryPrice"),
            row.get("entryMoney"),
            row.get("feeTotal"),
            row.get("remark") or "",
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]


def _first_present(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return row[key]
    return None


class ThsLedgerDataSource:
    """同花顺投资账本 MCP 适配器。"""

    name = SOURCE_NAME
    source_type = SOURCE_TYPE

    def __init__(
        self,
        *,
        client: StreamableHttpMcpClient | None = None,
        mcp_url: str | None = None,
        token_path: str | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self.mcp_url = mcp_url or settings.ths_ledger_mcp_url
        self.token_path = token_path or settings.ths_ledger_token_path
        self.timeout = timeout_seconds or settings.ths_ledger_timeout_seconds
        self._client = client

    @property
    def client(self) -> StreamableHttpMcpClient:
        if self._client is None:
            self._client = StreamableHttpMcpClient(
                self.mcp_url,
                token_store=OAuthTokenStore(self.token_path),
                timeout=self.timeout,
                client_name="stock-master",
            )
        return self._client

    # ------------------------------------------------------------------
    # 账户
    # ------------------------------------------------------------------
    def list_accounts(self) -> list[ThsLedgerAccount]:
        payload = self.client.call_tool_json("promptAccountSelection", {"scope": "all"})
        accounts: list[ThsLedgerAccount] = []
        if not isinstance(payload, dict):
            return accounts
        for group, rows in payload.items():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                account_id = str(row.get("id") or "").strip()
                if not account_id:
                    continue
                accounts.append(
                    ThsLedgerAccount(
                        account_id=account_id,
                        name=str(row.get("name") or account_id),
                        param=str(row.get("param") or "fundKey"),
                        group=str(group),
                        last_sync_time=row.get("lastSyncTime"),
                    )
                )
        return accounts

    def _account_params(self, accounts: list[ThsLedgerAccount]) -> dict[str, str]:
        params = {"fundKey": "", "rzrqFundKey": "", "manualId": ""}
        for account in accounts:
            key = account.param if account.param in params else "fundKey"
            existing = [item for item in params[key].split(",") if item]
            existing.append(account.account_id)
            params[key] = ",".join(existing)
        return params

    # ------------------------------------------------------------------
    # 资金流水
    # ------------------------------------------------------------------
    def fetch_money_history(
        self,
        account: ThsLedgerAccount,
        *,
        start_date: date,
        end_date: date,
        page_size: int = 100,
    ) -> ThsLedgerMoneyHistory:
        """拉单个账户的资金流水。

        必须按账户逐个查询：跨账户合并查询的返回行不带账户标识，无法归因。
        """

        params = {"fundKey": "", "rzrqFundKey": "", "manualId": ""}
        key = account.param if account.param in params else "fundKey"
        params[key] = account.account_id

        rows: list[dict[str, Any]] = []
        pages: list[dict[str, Any]] = []
        page = 1
        while True:
            payload = self.client.call_tool_json(
                "queryMoneyHistory",
                {
                    "page": str(page),
                    "count": str(page_size),
                    "startDate": start_date.strftime("%Y%m%d"),
                    "endDate": end_date.strftime("%Y%m%d"),
                    **params,
                },
            )
            if not isinstance(payload, dict):
                raise ThsLedgerError(f"资金流水返回结构异常：{type(payload).__name__}")
            if payload.get("error_code"):
                raise ThsLedgerError(
                    f"资金流水接口报错：{payload.get('error_code')} {payload.get('error_msg')}"
                )
            pages.append(payload)
            rows.extend(item for item in (payload.get("list") or []) if isinstance(item, dict))
            max_page = int(payload.get("maxPage") or 1)
            if page >= max_page:
                break
            page += 1

        trades, ignored_ops = self._normalize_trades(rows, account.account_id)
        return ThsLedgerMoneyHistory(
            account_id=account.account_id,
            trades=tuple(trades),
            ignored_ops=ignored_ops,
            raw_pages=tuple(pages),
        )

    def _normalize_trades(
        self, rows: list[dict[str, Any]], account_id: str
    ) -> tuple[list[ThsLedgerTrade], dict[str, int]]:
        seen: dict[str, int] = {}
        ignored: dict[str, int] = {}
        trades: list[ThsLedgerTrade] = []
        for row in rows:
            op_name = str(row.get("opName") or "").strip()
            side = TRADE_SIDES.get(op_name)
            if side is None:
                # 派息、缴税、新股入账等不是买卖流水，不能塞进持仓账本。
                if op_name:
                    ignored[op_name] = ignored.get(op_name, 0) + 1
                continue
            quantity = int(Decimal(str(row.get("entryCount") or 0)))
            if quantity <= 0:
                ignored[f"{op_name}(数量<=0)"] = ignored.get(f"{op_name}(数量<=0)", 0) + 1
                continue
            raw_symbol = str(row.get("stockCode") or "").strip()
            symbol = resolve_symbol(raw_symbol)
            raw_date = str(row.get("entryDate") or "").strip()
            try:
                trade_date = date.fromisoformat(raw_date)
            except ValueError as exc:
                raise ThsLedgerError(f"无法解析成交日期：{raw_date!r}") from exc

            base_key = _trade_fingerprint(account_id, row)
            occurrence = seen.get(base_key, 0)
            seen[base_key] = occurrence + 1
            fingerprint = base_key if occurrence == 0 else f"{base_key}-{occurrence}"

            trades.append(
                ThsLedgerTrade(
                    account_id=account_id,
                    trade_date=trade_date,
                    op_name=op_name,
                    side=side,
                    symbol=symbol,
                    security_name=str(row.get("stockName") or ""),
                    quantity=quantity,
                    price_quants=to_quants(row.get("entryPrice")),
                    amount_quants=to_quants(row.get("entryMoney")),
                    fee_quants=to_quants(row.get("feeTotal")),
                    fingerprint=fingerprint,
                    raw=row,
                )
            )
        return trades, ignored

    # ------------------------------------------------------------------
    # 持仓快照（交叉校验用）
    # ------------------------------------------------------------------
    def fetch_position_snapshot(
        self, accounts: list[ThsLedgerAccount]
    ) -> list[ThsLedgerAccountSnapshot]:
        snapshots: list[ThsLedgerAccountSnapshot] = []
        for account in accounts:
            payload = self.client.call_tool_json(
                "queryStockPosition",
                {
                    "fundKey": account.account_id if account.param == "fundKey" else "",
                    "rzrqFundKey": account.account_id
                    if account.param == "rzrqFundKey"
                    else "",
                    "manualId": account.account_id if account.param == "manualId" else "",
                },
            )
            snapshots.append(self._normalize_snapshot(account, payload))
        return snapshots

    def _normalize_snapshot(
        self, account: ThsLedgerAccount, payload: Any
    ) -> ThsLedgerAccountSnapshot:
        if not isinstance(payload, dict) or payload.get("error_code"):
            return ThsLedgerAccountSnapshot(
                account_id=account.account_id,
                available_funds_quants=0,
                reported_market_value_quants=0,
                total_asset_quants=0,
                total_liability_quants=0,
                status="unparsed",
                raw=payload if isinstance(payload, dict) else {"payload": payload},
            )

        raw_holdings = payload.get("holdings")
        holdings = raw_holdings if isinstance(raw_holdings, list) else []
        positions: list[ThsLedgerPositionRow] = []
        unparsed = 0
        for row in holdings:
            if not isinstance(row, dict):
                unparsed += 1
                continue
            raw_symbol = _first_present(row, ("stockCode", "code", "symbol", "stock_code"))
            raw_quantity = _first_present(
                row, ("stockCount", "count", "quantity", "holdCount", "currentCount")
            )
            if raw_symbol is None or raw_quantity is None:
                unparsed += 1
                continue
            try:
                symbol = resolve_symbol(str(raw_symbol))
            except UnresolvedSymbol:
                unparsed += 1
                continue
            positions.append(
                ThsLedgerPositionRow(
                    account_id=account.account_id,
                    symbol=symbol,
                    security_name=_first_present(row, ("stockName", "name")) or None,
                    quantity=int(Decimal(str(raw_quantity))),
                    average_cost_quants=to_quants(
                        _first_present(
                            row, ("costPrice", "avgPrice", "averageCost", "cost", "entryPrice")
                        )
                    ),
                    reported_market_value_quants=to_quants(
                        _first_present(
                            row, ("marketValue", "stockValue", "value", "amount")
                        )
                    ),
                )
            )

        if not holdings and not unparsed:
            status = "empty"
        elif unparsed:
            status = "unparsed"
        else:
            status = "ok"

        return ThsLedgerAccountSnapshot(
            account_id=account.account_id,
            available_funds_quants=to_quants(payload.get("availableFunds")),
            reported_market_value_quants=to_quants(payload.get("totalMarketValue")),
            total_asset_quants=to_quants(payload.get("totalAsset")),
            total_liability_quants=to_quants(payload.get("totalLiability")),
            positions=tuple(positions),
            status=status,
            unparsed_rows=unparsed,
            raw=payload,
        )

    # ------------------------------------------------------------------
    # 交叉校验
    # ------------------------------------------------------------------
    def fetch_day_profit_symbols(
        self, accounts: list[ThsLedgerAccount], *, trade_date: date
    ) -> set[str]:
        """当日盈亏里出现的标的集合，用来交叉校验重放出的持仓。"""

        if not accounts:
            return set()
        params = self._account_params(accounts)
        payload = self.client.call_tool_json(
            "queryDayProfitSummary",
            {
                "date": trade_date.strftime("%Y%m%d"),
                **params,
                "fundId": "",
                "custId": "",
            },
        )
        if not isinstance(payload, dict):
            return set()
        rows = (payload.get("profitlossCode") or {}).get("rows") or []
        symbols: set[str] = set()
        columns = (payload.get("profitlossCode") or {}).get("columns") or []
        code_index = columns.index("code") if "code" in columns else 2
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) <= code_index:
                continue
            try:
                symbols.add(resolve_symbol(str(row[code_index])))
            except UnresolvedSymbol:
                continue
        return symbols
