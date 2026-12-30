"""Export compact Chinese comparison tables from verified accounts in the research worktree."""

import argparse
import csv
import io
from decimal import Decimal as D
from hashlib import sha256

from scripts.research import short_signal_check as check, short_signal_pairs as p

run = p.run
LABELS = {
    "B": "低波高成交额", "L": "流动性冲击", "I": "行业相对强弱", "LI": "两者交集",
    "ML": "流动性等量", "MI": "行业等量", "MLI": "交集等量",
    "XL": "流动性失效退出", "XI": "行业失效退出", "XLI": "交集失效退出",
    "old": "原始纯股60日", "inc_stocks": "现有纯股60日", "exit_daily": "日检纯股60日",
}
SCENARIOS = {"F": "仅佣税过户", "base": "基础15bp", "stress": "压力50bp另计规费"}
HEAD = (
    "仅供研究", "区间", "起日", "止日", "结算", "成本", "统计", "方案", "对照",
    "计划起点", "有效起点", "夏普缺失", "净收益为正或提高数", "同户三升数",
    "累计净收益(%)", "年化净收益(%)", "带符号最大回撤(%)", "夏普", "最坏回撤(%)",
    "平均股票仓位(%)", "空仓日", "累计双向换手(倍)", "交易成本含冲击(元)",
    "其中佣金(元)", "其中冲击(元)", "红利补税(元)", "含补税总成本(元)",
    "税前股息(元)", "不含分红的价差及股本变化(元)", "期末权益(元)", "成交笔数",
    "适用偏移(交易日)", "同户三升偏移(交易日)",
)


def cases(name):
    for sup in (False, True):
        for fee in p.COSTS if name in p.CONTROL else run.book.FEES:
            yield sup, fee


def line(section, j, sup, fee, kind, name, control, entry):
    def number(k, multiple=1):
        value = entry.get(k)
        return "" if value is None else format(D(value)*multiple, ".6f")

    def offsets(key):
        return " ".join(map(str, entry.get(key, ())))

    def label(key):
        return "" if not key else f"{key} {LABELS[key]}"

    return (
        "是", f"重置{j}" if j else "连续", section["start"], section["end"],
        "补充" if sup else "严格", SCENARIOS[fee], kind, label(name), label(control),
        len(run.OFFSETS), entry["n"], entry.get("missing_sharpe"), entry["positive"],
        len(entry["wins"]) if "wins" in entry else "",
        number("total", 100), number("cagr", 100), number("drawdown", 100), number("sharpe"),
        number("worst_delta" if control else "worst", 100), number("exposure", 100),
        number("flat_days"), number("turnover"), number("friction"), number("commission"),
        number("impact"), number("tax"), number("charges"), number("stock_gross"),
        number("price_pnl"), number("final"), number("trades"), offsets("offsets"), offsets("wins"),
    )


def records(section, j, rows):
    for name in (*p.TRIALS, *p.CONTROL):
        for sup, fee in cases(name):
            info = p.absolute(rows, name, sup, fee)
            info["offsets"] = [
                i for i in run.OFFSETS if p.valid(rows[name, sup, fee, i])
            ]
            yield line(section, j, sup, fee, "有效户中位数", name, "", info)
    for a, b in (*p.PAIRS, *p.CONTEXT):
        for sup, fee in cases(b):
            info = p.pair(rows, a, b, sup, fee)
            label = "历史参照差" if b in p.CONTROL else "同户配对差"
            yield line(section, j, sup, fee, label, a, b, info)
    for sup, fee in cases("LI"):
        info = p.interaction(rows, sup, fee)
        yield line(section, j, sup, fee, "同户交互差 LI-L-I+B", "LI", "", info)


def export(path, checksum):
    receipt, summaries, traces = check.load(path, checksum)
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(HEAD)
    count = 0
    for j, (sec, rows) in enumerate(zip(receipt["accounts"], summaries, strict=True)):
        for record in records(sec, j, rows):
            if len(record) != len(HEAD):
                raise ValueError("missing field")
            writer.writerow(record)
            count += 1
    payload = buf.getvalue().encode("utf-8-sig")
    target = run.FOLDER / path.name.replace("-accounts.json.gz", "-comparisons.csv")
    if (len(payload) > 1_500_000 or count != 7*(60+12+66+48+6)
            or path.parent != run.FOLDER or target == path):
        raise ValueError("incomplete or oversized export")
    with target.open("xb") as output:
        output.write(payload)
    if target.read_bytes() != payload:
        raise ValueError("failed comparison readback")
    print(target, count, len(payload), sha256(payload).hexdigest())
    print("verified trades", {k: len(v) for k, v in traces.items()})
    for a, b in p.PAIRS:
        print(a, b, p.gate(summaries[0], a, b))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    export(run.FOLDER / args.accounts, args.sha256)
