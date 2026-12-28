"""研究资格门槛：把 training_ic_v1 复核结论固化为可机读的晋级门禁。

默认 fail-closed：任一门槛未通过即退出 1，禁止把研究产物晋级为模拟盘、
实盘或加仓依据。``--report`` 只输出 JSON 摘要并返回 0，供 CI 在「研究尚未
达标」时仍能检查门槛脚本自身可用，不把研究失败转成构建失败。

门槛依据：aiDoc/research/20261228-0940-training-ic-v1-independent-review.md
当前状态：aiDoc/plans/research-qualification-gates.md
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ARTIFACT = (
    REPO_ROOT / "backend" / "data" / "backtests" / "20261226-1527-stock-replay.json"
)

MIN_TRADING_DAYS = 720  # 至少 3 年，覆盖牛熊震荡
MIN_ROLLING_WINDOWS = 12
MIN_IC_OBSERVATIONS = 40
MIN_EXECUTION_RATIO = 0.80  # status 口径成交数 / base 口径成交数
MAX_MISSING_REFERENCE_RATE = 0.05
MIN_BATCH_ACCEPTANCE = 0.90
MIN_PRICE_CHECK_SYMBOLS = 100

EVIDENCE_KEYS = (
    "sensitivity_surface",
    "slippage_tiers",
    "cash_yield",
    "neutralization",
)


@dataclass(frozen=True)
class Check:
    gate: str
    name: str
    ok: bool
    detail: str


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _flag(value: Any) -> bool:
    return value is True


def evaluate(artifact: dict[str, Any]) -> list[Check]:
    """只读评估一份回测产物，返回全部门槛的检查结果（不落盘、不改产物）。"""
    data = _mapping(artifact.get("data"))
    policy = _mapping(artifact.get("policy"))
    config = _mapping(artifact.get("config"))
    benchmark = _mapping(artifact.get("benchmark"))
    gate_exit = _mapping(_mapping(artifact.get("as_stored")).get("gate_exit"))
    base = _mapping(gate_exit.get("top20_base"))
    status = _mapping(gate_exit.get("top20_status"))
    audit = _mapping(status.get("audit"))
    bands = _mapping(audit.get("bands"))
    checks: list[Check] = []

    # G1 研究有效性三项验证
    flags = {
        name: _flag(artifact.get(name))
        for name in ("pit_verified", "tradability_verified", "survivorship_bias_resolved")
    }
    missing = [name for name, ok in flags.items() if not ok]
    checks.append(
        Check(
            "G1",
            "PIT / 可交易性 / 幸存者偏差三项验证",
            not missing,
            "三项全为 true" if not missing else f"仍未验证：{', '.join(missing)}",
        )
    )

    # G2 研究标签必须先摘掉才谈晋级
    research_only = artifact.get("research_only")
    checks.append(
        Check(
            "G2",
            "产物已脱离 research_only",
            research_only is False,
            "research_only=false" if research_only is False else f"research_only={research_only!r}",
        )
    )

    # G3 样本长度与滚动窗口数
    days = len(_rows(artifact.get("days")))
    windows = len(_rows(artifact.get("rolling")))
    ok = days >= MIN_TRADING_DAYS and windows >= MIN_ROLLING_WINDOWS
    checks.append(
        Check(
            "G3",
            "样本长度与滚动窗口",
            ok,
            f"交易日 {days}/{MIN_TRADING_DAYS}，滚动窗 {windows}/{MIN_ROLLING_WINDOWS}",
        )
    )

    # G4 基准与策略股息口径一致
    btype = str(benchmark.get("type") or "")
    dividend_ok = "total" in btype.lower() or _flag(benchmark.get("dividend_included"))
    checks.append(
        Check(
            "G4",
            "全收益基准（股息口径一致）",
            dividend_ok,
            f"benchmark.type={btype!r}" if btype else "缺少 benchmark.type",
        )
    )

    # G5 base 与 status 两套执行口径收敛
    base_trades = _int(base.get("trades"))
    status_trades = _int(status.get("trades"))
    security_days = _int(audit.get("security_days"))
    missing_reference = _int(bands.get("missing_reference"))
    ratio = status_trades / base_trades if base_trades else 0.0
    missing_rate = missing_reference / security_days if security_days else 1.0
    ok = (
        base_trades > 0
        and ratio >= MIN_EXECUTION_RATIO
        and missing_rate <= MAX_MISSING_REFERENCE_RATE
    )
    checks.append(
        Check(
            "G5",
            "执行口径收敛与涨跌停参考价覆盖",
            ok,
            (
                f"成交 status/base={status_trades}/{base_trades} "
                f"({ratio:.1%}，需 ≥{MIN_EXECUTION_RATIO:.0%})；"
                f"missing_reference={missing_reference}/{security_days} "
                f"({missing_rate:.1%}，需 ≤{MAX_MISSING_REFERENCE_RATE:.0%})"
            ),
        )
    )

    # G6 因子评估口径：IC 视界、观察数、方向翻转、相关性聚类去重
    horizon = _int(policy.get("ic_horizon"))
    interval = _int(config.get("rebalance_interval"))
    observations = _int(policy.get("min_ic_observations"))
    flip = policy.get("allow_flip_min_training_days")
    flip_off = flip is None or flip is False or flip == 0 or flip == "off"
    dedup = str(policy.get("deduplication") or "")
    clustered = "cluster" in dedup or "correlation" in dedup
    multi_horizon = _flag(policy.get("multi_horizon_ic"))
    horizon_ok = (interval > 0 and 5 <= horizon <= interval) or multi_horizon
    failures = []
    if not horizon_ok:
        failures.append(f"ic_horizon={horizon} 未对齐持有期 {interval}（需 5~{interval} 或多视界）")
    if observations < MIN_IC_OBSERVATIONS:
        failures.append(f"min_ic_observations={observations} < {MIN_IC_OBSERVATIONS}")
    if not flip_off:
        failures.append(f"方向翻转仍开启（allow_flip_min_training_days={flip}）")
    if not clustered:
        failures.append(f"去重规则 {dedup!r} 未覆盖相关性聚类")
    checks.append(
        Check(
            "G6",
            "因子评估口径",
            not failures,
            "；".join(failures) if failures else "IC 视界/观察数/方向翻转/相关性去重均达标",
        )
    )

    # G7 数据完整性：状态表覆盖末日、批次接受率、价格抽验覆盖
    tail = _rows(data.get("stock_market_tail"))
    batch_fields = [str(x) for x in _rows(data.get("batch_fields"))]
    rates: list[float] = []
    for raw in _rows(data.get("batches")):
        row = dict(zip(batch_fields, raw, strict=False)) if not isinstance(raw, dict) else raw
        total = _int(row.get("row_count"))
        if total >= 1000:
            rates.append(_int(row.get("accepted_count")) / total)
    worst_rate = min(rates) if rates else 0.0
    symbols = _int(_mapping(data.get("price_check")).get("symbols"))
    failures = []
    if tail:
        failures.append(f"状态表未到回测末日，尾部 {len(tail)} 天未核验")
    if worst_rate < MIN_BATCH_ACCEPTANCE:
        failures.append(f"主 dump 批次接受率 {worst_rate:.1%} < {MIN_BATCH_ACCEPTANCE:.0%}")
    if symbols < MIN_PRICE_CHECK_SYMBOLS:
        failures.append(f"价格抽验仅 {symbols} 只 < {MIN_PRICE_CHECK_SYMBOLS}")
    checks.append(
        Check(
            "G7",
            "数据完整性",
            not failures,
            "；".join(failures) if failures else "状态覆盖、批次接受率与价格抽验均达标",
        )
    )

    # G8 稳健性证据登记（参数敏感性面、滑点分档、现金收益、中性化）
    evidence = _mapping(artifact.get("qualification_evidence"))
    absent = [key for key in EVIDENCE_KEYS if not _evidence_ok(evidence.get(key))]
    checks.append(
        Check(
            "G8",
            "稳健性与口径证据",
            not absent,
            "四项证据齐备" if not absent else f"缺证据：{', '.join(absent)}",
        )
    )
    return checks


def _evidence_ok(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, str) and value:
        return (REPO_ROOT / value).exists() or Path(value).exists()
    return False


def summary(artifact_path: Path, artifact: dict[str, Any], checks: list[Check]) -> dict[str, Any]:
    passed = sum(1 for check in checks if check.ok)
    try:
        shown = str(artifact_path.relative_to(REPO_ROOT)).replace("\\", "/")
    except ValueError:
        shown = str(artifact_path).replace("\\", "/")
    return {
        "artifact": shown,
        "revision": artifact.get("revision"),
        "decision": "allow" if passed == len(checks) else "reject",
        "passed": passed,
        "total": len(checks),
        "checks": [asdict(check) for check in checks],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=Path, default=DEFAULT_ARTIFACT)
    parser.add_argument(
        "--report",
        action="store_true",
        help="输出 JSON 摘要且总是返回 0；CI 用，不把研究未达标转成构建失败",
    )
    args = parser.parse_args(argv)
    path = args.artifact if args.artifact.is_absolute() else REPO_ROOT / args.artifact
    try:
        artifact = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        print(f"无法读取回测产物 {path}: {error}")
        return 2
    checks = evaluate(artifact)
    result = summary(path, artifact, checks)
    if args.report:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    passed = result["passed"]
    print(f"研究资格门槛检查：{result['decision'].upper()} ({passed}/{result['total']} 通过)")
    for check in checks:
        mark = "PASS" if check.ok else "FAIL"
        print(f"  [{mark}] {check.gate} {check.name}：{check.detail}")
    if passed == result["total"]:
        print("结论：门槛齐备，可进入下一阶段评审（仍不自动授权实盘）。")
        return 0
    print("结论：禁止晋级——不得进入模拟盘/实盘/加仓，也不得把业绩数字用作决策依据。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
