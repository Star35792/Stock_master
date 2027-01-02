"""fuyao 同花顺财报披露日侦察脚本（只读，不落库）。

目的：在正式接入前验证 fuyao.aicubes.cn 财报接口的关键前提——

P0  鉴权与连通性
P1  时间窗口下界（10 年窗口的真实数据起点，能否覆盖 2017 甚至 2016）
P2  披露日 report_date_ms 质量（缺失率、负值、超期、季度齐全度）
P3  退市股覆盖（乐视网 300104.SZ，2021 年退市）
P4  与本地 fundamental.financial_statement 既有披露日交叉核对

按项目规则：本脚本只读外部接口与本地库，不写 raw、不发布；结果仅打印。
网络请求串行、失败退避；daily_limited 立即中止，明日再试。

运行（backend/ 为工作目录）：
    FUYAO_API_KEY=... uv run python -m scripts.research.fuyao_financials_recon
或先把 FUYAO_API_KEY 写入 backend/.env。
"""

from __future__ import annotations

import json
import os
import time
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import httpx

BASE_URL = "https://fuyao.aicubes.cn"
CST = ZoneInfo("Asia/Shanghai")

# 探针标的：大盘蓝筹（长历史）+ 创业板 + 已退市股（验证覆盖）
TARGETS = [
    ("600519.SH", "贵州茅台", "2001 上市，历史最长"),
    ("000001.SZ", "平安银行", "深市主板"),
    ("300750.SZ", "宁德时代", "创业板"),
    ("300104.SZ", "乐视网", "2021 年退市，验证退市覆盖"),
]

STATEMENT_ENDPOINTS = {
    "income": "income-statements",
    "balance": "balance-sheets",
    "cashflow": "cash-flow-statements",
}

# A 股法定披露上限（月末日），用于披露 lag 合理性判断
MAX_LAG_DAYS_BY_PERIOD = {"Q1": 120, "Q2": 245, "Q3": 305, "FY": 150}


def _ms(d: date) -> int:
    from datetime import datetime

    return int(datetime(d.year, d.month, d.day, tzinfo=CST).timestamp() * 1000)


def _d(ms: int) -> date:
    from datetime import datetime

    return datetime.fromtimestamp(ms / 1000, tz=CST).date()


def load_api_key() -> str | None:
    for name in ("FUYAO_API_KEY", "HITHINK_FINANCE_API_KEY"):
        key = os.environ.get(name)
        if key:
            return key.strip()
    env = Path(".env")
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            for name in ("FUYAO_API_KEY", "HITHINK_FINANCE_API_KEY"):
                if line.strip().startswith(f"{name}="):
                    return line.split("=", 1)[1].strip().strip("'\"") or None
    return None


class Client:
    """串行客户端：429 按 message 区分退避/中止。"""

    def __init__(self, key: str):
        self.h = {"X-api-key": key}
        self.calls = 0

    def get(self, path: str, params: dict) -> tuple[int | None, dict | None, str]:
        """返回 (http_status, envelope, note)。envelope 为 None 表示未拿到信封。"""
        url = f"{BASE_URL}{path}"
        for attempt in range(4):
            self.calls += 1
            try:
                resp = httpx.get(url, params=params, headers=self.h, timeout=30)
            except httpx.HTTPError as exc:
                return None, None, f"http_error:{exc}"
            if resp.status_code != 429:
                try:
                    return resp.status_code, resp.json(), "ok"
                except ValueError:
                    return resp.status_code, None, "non_json_body"
            message = ""
            try:
                message = str(resp.json().get("message", ""))
            except ValueError:
                pass
            if "daily_limited" in message:
                return 429, None, "daily_limited: 今日额度已满，停止重试"
            wait = 20 * (attempt + 1)
            print(f"    rate_limited，退避 {wait}s 后重试 …")
            time.sleep(wait)
        return 429, None, "rate_limited: 多次退避仍限流"


def fetch_statements(client: Client, kind: str, thscode: str, start: date, end: date):
    return client.get(
        f"/api/a-share/financials/{STATEMENT_ENDPOINTS[kind]}",
        {
            "thscode": thscode,
            "period": "quarterly",
            "start": _ms(start),
            "end": _ms(end),
        },
    )


def analyze_periods(rows: list[dict], source: str) -> dict:
    """对一批财报行做披露日质量分析。"""
    report = {
        "rows": len(rows),
        "min_period_end": None,
        "max_period_end": None,
        "missing_report_date": 0,
        "negative_lag": 0,
        "overdue_lag": 0,
        "lag_p50_days": None,
        "lag_p90_days": None,
        "periods_by_year": {},
        "offenders": [],
    }
    lags: list[int] = []
    for r in rows:
        pe, rd = r.get("period_end_ms"), r.get("report_date_ms")
        fy, fp = r.get("fiscal_year"), r.get("fiscal_period")
        if pe is not None:
            pe_d = _d(pe)
            report["min_period_end"] = min(report["min_period_end"] or pe_d, pe_d)
            report["max_period_end"] = max(report["max_period_end"] or pe_d, pe_d)
            ymap = report["periods_by_year"].setdefault(fy, [])
            if fp not in ymap:
                ymap.append(fp)
        if rd is None:
            report["missing_report_date"] += 1
            continue
        lag_days = (rd - pe) / 86400000 if pe is not None else None
        if lag_days is not None:
            if lag_days < 0:
                report["negative_lag"] += 1
                report["offenders"].append(
                    f"{fy}{fp} 披露早于期末 {lag_days:.0f} 天（不可能，疑似口径错误）"
                )
                continue
            lags.append(int(lag_days))
            limit = MAX_LAG_DAYS_BY_PERIOD.get(fp, 200)
            if lag_days > limit + 90:  # 超法定上限 90 天以上，疑似重列/晚披露
                report["overdue_lag"] += 1
                report["offenders"].append(
                    f"{fy}{fp} 披露滞后 {lag_days:.0f} 天（法定上限约 {limit} 天）"
                )
    if lags:
        lags.sort()
        report["lag_p50_days"] = lags[len(lags) // 2]
        report["lag_p90_days"] = lags[int(len(lags) * 0.9)]
    report["offenders"] = report["offenders"][:8]
    if not report["rows"]:
        report["note"] = f"{source}: 空数据"
    return report


def cross_check_db(rows: list[dict], kind: str, thscode: str) -> dict:
    """与本地 fundamental.financial_statement 的披露日按
    (symbol, period_end, statement_type) 交叉核对。"""
    if not rows:
        return {"matched": 0}
    con = duckdb.connect("data/stock_master.duckdb", read_only=True)
    try:
        db_rows = con.execute(
            """
            select statement_type, period_end, report_date
            from fundamental.financial_statement
            where symbol = ? and period_end >= date '2022-01-01'
            """,
            [thscode],
        ).fetchall()
    finally:
        con.close()
    kind_map = {"income": "income", "balance": "balance", "cashflow": "cash_flow"}
    db_map = {(t, p): rd for t, p, rd in db_rows}
    matched = agree = disagree = 0
    samples = []
    for r in rows:
        pe, rd = r.get("period_end_ms"), r.get("report_date_ms")
        if pe is None or rd is None:
            continue
        pe_d = _d(pe)
        api_rd = _d(rd)
        key = (kind_map.get(kind, kind), pe_d)
        if key not in db_map:
            continue
        matched += 1
        db_rd = db_map[key]
        if db_rd == api_rd:
            agree += 1
        else:
            disagree += 1
            if len(samples) < 5:
                samples.append(f"{thscode} {pe_d} 本地 {db_rd} vs API {api_rd}")
    return {"matched": matched, "agree": agree, "disagree": disagree, "samples": samples}


def main() -> int:
    key = load_api_key()
    if not key:
        print("未找到 FUYAO_API_KEY（环境变量或 backend/.env），请先签发并配置。")
        return 2
    client = Client(key)
    summary: dict = {"probe_time": date.today().isoformat(), "api_calls": 0}

    # ---- P0 连通性 ----
    print("== P0 连通性 ==")
    status, env, note = client.get(
        "/api/a-share/calendar/trading-days",
        {"start_date": "20261201", "end_date": "20261231"},
    )
    if env is None or env.get("code") not in (0,):
        print(f"  连通失败: http={status} note={note} env={env}")
        return 1
    print(f"  ok，交易日 {len(env['data']['item'])} 天")

    # ---- P1 窗口下界探测（茅台利润表）----
    print("== P1 时间窗口下界 ==")
    probes = [
        (date(2016, 1, 1), date(2016, 12, 31), "2016 单年"),
        (date(2011, 1, 1), date(2021, 12, 31), "2011→2021 满 10 年"),
        (date(2006, 1, 1), date(2016, 12, 31), "2006→2016 满 10 年"),
    ]
    lower_bound = None
    for start, end, label in probes:
        status, env, note = fetch_statements(client, "income", "600519.SH", start, end)
        code = env.get("code") if env else None
        data = (env or {}).get("data") or {}
        rows = data.get("item") or []
        info = ""
        if rows:
            pe = _d(rows[-1]["period_end_ms"])
            raw_tail = [
                (r.get("fiscal_year"), r.get("fiscal_period"),
                 r.get("period_end_ms"), r.get("report_date_ms"))
                for r in rows[-3:]
            ]
            info = f"返回 {len(rows)} 期，最早 period_end={pe}，末3行原始时间戳={raw_tail}"
            if lower_bound is None or pe < lower_bound:
                lower_bound = pe
        print(f"  [{label}] http={status} code={code} {info or note}")
        time.sleep(0.6)
    summary["income_lower_bound"] = str(lower_bound) if lower_bound else None

    # ---- P2/P3/P4 三表 + 各标的披露日质量 ----
    print("== P2/P3/P4 披露日质量与覆盖 ==")
    for thscode, name, note in TARGETS:
        kinds = list(STATEMENT_ENDPOINTS) if thscode == "600519.SH" else ["income"]
        print(f"  {thscode} {name}（{note}）")
        for kind in kinds:
            status, env, err = fetch_statements(
                client, kind, thscode, date(2017, 1, 1), date(2026, 12, 31))
            data = (env or {}).get("data") or {}
            rows = data.get("item") or []
            if (env or {}).get("code") != 0:
                code = env.get("code") if env else None
                msg = env.get("message") if env else None
                print(f"    {kind}: code={code} message={msg} {err}")
                continue
            rep = analyze_periods(rows, f"{thscode}.{kind}")
            rep["cross_check_db"] = cross_check_db(rows, kind, thscode)
            print(f"    {kind}: {json.dumps(rep, ensure_ascii=False, default=str)}")
            time.sleep(0.6)
        time.sleep(0.6)

    summary["api_calls"] = client.calls
    print("\n== 汇总 ==")
    print(json.dumps(summary, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
