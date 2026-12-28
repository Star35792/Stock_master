import os
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
from openpyxl.utils import get_column_letter

def xl_color(css_hex: str) -> str:
    value = css_hex.removeprefix("#").upper()
    if len(value) != 6:
        raise ValueError(f"Expected #RRGGBB, got: {css_hex}")
    return "FF" + value

# Constants
XL_PRIMARY = xl_color("#4472C4")
XL_PRIMARY_DARK = xl_color("#2F5597")
XL_LIGHT = xl_color("#D9E2F3")
XL_GREEN_LIGHT = xl_color("#C6EFCE")
XL_GREEN_DARK = xl_color("#006100")
XL_RED_LIGHT = xl_color("#FFC7CE")
XL_RED_DARK = xl_color("#9C0006")
XL_YELLOW_LIGHT = xl_color("#FFEB9C")
XL_YELLOW_DARK = xl_color("#9C6500")
XL_BORDER = xl_color("#BFBFBF")
XL_WHITE = xl_color("#FFFFFF")
XL_BLACK = xl_color("#000000")
XL_GRAY = xl_color("#F2F2F2")

thin_side = Side(style="thin", color=XL_BORDER)
thin_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

OUTPUT_XLSX = "D:/code/stock_master/outputs/low_price_oversold_screen_20261016.xlsx"
os.makedirs(os.path.dirname(OUTPUT_XLSX), exist_ok=True)

wb = Workbook()
wb.properties.title = "低价超跌反弹选股二次筛选"

# ============= Sheet 1: 明细 =============
ws_detail = wb.active
ws_detail.title = "初选明细"

headers = [
    "序号", "代码", "名称", "交易所", "最新价", "5日涨幅", "20日涨幅",
    "20日均额(万)", "综合评分", "二次筛选结论", "核心逻辑/风险", "三季报披露日", "备注"
]

data = [
    [1, "002735.SZ", "王子新材", "SZ", 10.14, -4.97, -15.08, 36729.18, 0.8662, "保留观察", "三季报净利+37%改善，但H1下滑；控股股东2026年3月公告减持3%（7月已完成部分）", "已披露", "减持压力仍在，仓位宜轻"],
    [2, "600479.SH", "千金药业", "SH", 11.59, -4.45, -16.38, 85164.06, 0.8421, "重点保留", "H1净利+41.59%，株洲国资背景；基本面稳健，股息稳定", "10月28日", "10月23日有1995万股解禁，短期承压"],
    [3, "002041.SZ", "登海种业", "SZ", 9.70, -4.24, -16.23, 55530.64, 0.7939, "谨慎保留", "H1净利+41%，种业+粮食安全题材；玉米种子市占率领先", "10月27日", "PE约80倍估值偏高，Q2现金流差，三季度营收能否转正关键"],
    [4, "002320.SZ", "海峡股份", "SZ", 6.00, -4.46, -15.13, 34357.27, 0.7259, "剔除", "前三季净利-32.11%，ROE仅2.96%；海南轮渡业务受疫情后客流恢复缓慢拖累", "已披露", "业绩下滑明显，不纳入"],
    [5, "300265.SZ", "通光线缆", "SZ", 11.31, -4.88, -17.75, 24921.41, 0.7237, "剔除", "H1归母净利-1960万，同比-210.81%；输电线缆毛利率跌至7%", "10月22日", "控股股东2026年2月起减持中，应收账款占比55%"],
    [6, "002843.SZ", "泰嘉股份", "SZ", 13.75, -4.98, -17.52, 11224.50, 0.7171, "重点保留", "锯切行业龙头，H1扣非净利+1.3%基本平稳；控股股东减持计划7月已实施完毕", "10月23日", "估值低、业绩稳，但缺乏强催化剂"],
    [7, "300131.SZ", "英唐智控", "SZ", 13.44, 3.38, -15.26, 91599.19, 0.7149, "剔除", "H1归母净利-289.63万，同比-109.42%；实控人质押高、有被动减持先例", "10月30日", "OCS转型故事美但业绩未兑现"],
    [8, "002654.SZ", "万润科技", "SZ", 11.36, -4.05, -18.33, 43825.45, 0.7083, "保留观察", "H1归母净利+94.19%，但营收同比-5.39%；湖北省国资背景", "10月29日", "负债率64.5%，融资余额高，偏题材驱动"],
    [9, "603499.SH", "翔港科技", "SH", 11.90, -4.42, -15.66, 5204.14, 0.6864, "保留观察", "H1净利8259万同比+5.45%，包装印刷主业回暖；PE 43倍", "10月23日", "实控人及其一致行动人有股权质押，9月协议转让8.14%股份"],
    [10, "300562.SZ", "乐心股份", "SZ", 13.99, -4.11, -18.90, 26571.97, 0.6864, "重点保留", "H1归母净利6004万同比+41.96%，现金流良好；医疗器械+智能穿戴+智算合资", "10月27日", "9月更名乐心股份，新增智算概念，估值PE约30倍合理"],
    [11, "002602.SZ", "世纪华通", "SZ", 12.84, -3.46, -20.54, 131542.83, 0.6798, "重点保留", "H1归母净利45亿同比+69.51%，现金流44.97亿；出海游戏龙头，PE约12倍", "10月29日", "商誉117亿、大股东减持完成0.71%，不是典型低价小盘"],
    [12, "600531.SH", "豫光金铅", "SH", 10.59, -3.46, -17.07, 33393.41, 0.6776, "保留观察", "前三季净利6.21亿同比+11.99%，铅锌金银综合冶炼", "已披露", "负债率72%，现金流差，银价金价波动影响大"],
    [13, "002272.SZ", "川润股份", "SZ", 12.99, -4.63, -23.63, 35428.99, 0.6754, "剔除", "H1亏损3328万，ROE-2.26%；液冷/机器人/光伏概念多但无业绩支撑", "10月30日", "连续亏损，拟定增募资，回避"],
    [14, "002455.SZ", "百川股份", "SZ", 6.56, -4.65, -15.25, 14415.96, 0.6754, "剔除", "H1净利7077万同比+31%，但负债率77.29%，流动比率仅0.50；2025年曾经亏损", "10月28日", "偿债压力大，化工周期下行风险"],
    [15, "600589.SH", "大位科技", "SH", 6.83, -3.67, -16.40, 49053.24, 0.6711, "剔除", "H1亏损6974万，资产负债率85.62%；曾用名*ST榕泰，刚摘帽不久", "10月29日", "核心股东质押触发预警线，股价接近平仓线，风险极高"],
    [16, "002165.SZ", "红宝丽", "SZ", 6.66, -4.58, -17.98, 46026.32, 0.6601, "剔除", "H1亏损847.94万，同比-134.77%；环氧丙烷价格波动+大股东减持", "10月30日", "业绩首亏，短期难有基本面支撑"],
    [17, "601636.SH", "旗滨集团", "SH", 4.99, -4.41, -15.57, 29187.15, 0.6557, "数据冲突", "三季报数据与半年报严重矛盾（H1亏1.8亿 vs 前三季赚36.58亿），无法验证", "10月30日", "待三季报正式披露后再评估"],
    [18, "002706.SZ", "良信股份", "SZ", 7.97, -4.09, -16.11, 19552.58, 0.6557, "保留观察", "H1净利1.54亿但同比-37.51%；低压电器龙头，数据中心/新能源布局", "10月30日", "地产拖累智能楼宇业务，但数据中心订单有看点"],
    [19, "300818.SZ", "耐普矿机", "SZ", 14.93, -4.54, -18.10, 5165.76, 0.6382, "剔除", "2026中报首亏，前三季营收-22.46%、净利-48.07%；矿机周期下行", "10月30日", "业绩持续恶化，回避"],
    [20, "002161.SZ", "远望谷", "SZ", 5.92, -4.05, -15.91, 28108.46, 0.6338, "剔除", "H1归母净利-0.96亿，同比-233%；主业项目验收推迟，扣非亏损", "10月30日", "RFID概念多但业绩差，短期难反转"],
]

# Title
ws_detail.merge_cells("A1:M1")
ws_detail["A1"] = "低价超跌反弹选股二次筛选（数据截至2026-10-14）"
ws_detail["A1"].font = Font(name="微软雅黑", size=14, bold=True, color=XL_WHITE)
ws_detail["A1"].fill = PatternFill("solid", fgColor=XL_PRIMARY_DARK)
ws_detail["A1"].alignment = Alignment(horizontal="center", vertical="center")
ws_detail.row_dimensions[1].height = 30

# Headers
for col, h in enumerate(headers, 1):
    cell = ws_detail.cell(row=2, column=col, value=h)
    cell.font = Font(name="微软雅黑", bold=True, color=XL_WHITE)
    cell.fill = PatternFill("solid", fgColor=XL_PRIMARY)
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    cell.border = thin_border

# Data
for r_idx, row in enumerate(data, 3):
    for c_idx, val in enumerate(row, 1):
        cell = ws_detail.cell(row=r_idx, column=c_idx, value=val)
        cell.border = thin_border
        cell.font = Font(name="微软雅黑", size=10)
        if c_idx in [5, 6, 7]:
            cell.number_format = "0.00"
            cell.alignment = Alignment(horizontal="right")
        elif c_idx == 8:
            cell.number_format = "#,##0.00"
            cell.alignment = Alignment(horizontal="right")
        elif c_idx == 9:
            cell.number_format = "0.0000"
            cell.alignment = Alignment(horizontal="right")
        elif c_idx in [10]:
            cell.alignment = Alignment(horizontal="center", vertical="center")
        elif c_idx in [11, 13]:
            cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        else:
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

# Conditional formatting by conclusion
for r_idx, row in enumerate(data, 3):
    conclusion = row[9]
    cell = ws_detail.cell(row=r_idx, column=10)
    if conclusion == "重点保留":
        cell.fill = PatternFill("solid", fgColor=XL_GREEN_LIGHT)
        cell.font = Font(name="微软雅黑", size=10, bold=True, color=XL_GREEN_DARK)
    elif conclusion == "保留观察":
        cell.fill = PatternFill("solid", fgColor=XL_YELLOW_LIGHT)
        cell.font = Font(name="微软雅黑", size=10, color=XL_YELLOW_DARK)
    elif conclusion == "剔除":
        cell.fill = PatternFill("solid", fgColor=XL_RED_LIGHT)
        cell.font = Font(name="微软雅黑", size=10, bold=True, color=XL_RED_DARK)
    elif conclusion == "数据冲突":
        cell.fill = PatternFill("solid", fgColor=XL_GRAY)
        cell.font = Font(name="微软雅黑", size=10, bold=True, color=XL_BLACK)

# Column widths
col_widths = [6, 12, 12, 8, 10, 10, 10, 14, 10, 12, 55, 12, 28]
for i, w in enumerate(col_widths, 1):
    ws_detail.column_dimensions[get_column_letter(i)].width = w

# Freeze and filter
ws_detail.freeze_panes = "A3"
ws_detail.auto_filter.ref = f"A2:M{2 + len(data)}"

# ============= Sheet 2: 推荐名单 =============
ws_rec = wb.create_sheet("推荐名单")

ws_rec.merge_cells("A1:G1")
ws_rec["A1"] = "二次筛选后推荐名单（按基本面确定性排序）"
ws_rec["A1"].font = Font(name="微软雅黑", size=14, bold=True, color=XL_WHITE)
ws_rec["A1"].fill = PatternFill("solid", fgColor=XL_PRIMARY_DARK)
ws_rec["A1"].alignment = Alignment(horizontal="center", vertical="center")
ws_rec.row_dimensions[1].height = 30

rec_headers = ["排序", "代码", "名称", "最新价", "20日跌幅", "入选理由", "风险点/跟踪事项"]
for col, h in enumerate(rec_headers, 1):
    cell = ws_rec.cell(row=2, column=col, value=h)
    cell.font = Font(name="微软雅黑", bold=True, color=XL_WHITE)
    cell.fill = PatternFill("solid", fgColor=XL_PRIMARY)
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    cell.border = thin_border

rec_data = [
    [1, "600479.SH", "千金药业", 11.59, -16.38, "H1净利+41.59%，国资背景，中药+消费品双轮驱动，基本面稳健", "10月23日解禁1995万股；关注三季报能否延续增长"],
    [2, "002843.SZ", "泰嘉股份", 13.75, -17.52, "锯切行业龙头，H1扣非净利+1.3%基本平稳，控股股东减持已完成，估值低", "缺乏强催化剂；三季报需验证电源业务进展"],
    [3, "300562.SZ", "乐心股份", 13.99, -18.90, "H1净利+41.96%，现金流良好，医疗器械主业稳，新增智算合资概念", "智算合资贡献有限；三季报需验证Q3环比"],
    [4, "002602.SZ", "世纪华通", 12.84, -20.54, "H1净利45亿同比+69%，出海游戏龙头，《Whiteout Survival》等爆款持续，PE约12倍", "商誉117亿、大股东减持0.71%；非典型低价小盘，但基本面最强"],
    [5, "002041.SZ", "登海种业", 9.70, -16.23, "H1净利+41%，种业龙头+粮食安全题材；玉米种子占收入90%", "PE约80倍估值高，Q2现金流差，三季报营收能否转正关键"],
    [6, "002735.SZ", "王子新材", 10.14, -15.08, "三季报净利+37%改善，消费电子+新能源包装", "控股股东减持已完成部分，H1业绩下滑，持续性待验证"],
    [7, "002654.SZ", "万润科技", 11.36, -18.33, "H1净利+94%，国资背景，LED+存储+综合能源", "营收下滑5.39%，负债率64.5%，融资余额高"],
    [8, "600531.SH", "豫光金铅", 10.59, -17.07, "前三季净利+11.99%，铅锌金银综合冶炼，低价金属股", "负债率72%，现金流差，金价银价波动大"],
    [9, "002706.SZ", "良信股份", 7.97, -16.11, "低压电器龙头，数据中心/新能源布局，机构看好", "H1净利-37%，地产拖累智能楼宇业务"],
    [10, "603499.SH", "翔港科技", 11.90, -15.66, "H1净利+5.45%，包装印刷主业回暖", "实控人质押+协议转让8.14%，PE 43倍不便宜"],
]

for r_idx, row in enumerate(rec_data, 3):
    for c_idx, val in enumerate(row, 1):
        cell = ws_rec.cell(row=r_idx, column=c_idx, value=val)
        cell.border = thin_border
        cell.font = Font(name="微软雅黑", size=10)
        if c_idx == 4:
            cell.number_format = "0.00"
            cell.alignment = Alignment(horizontal="right")
        elif c_idx == 5:
            cell.number_format = "0.00"
            cell.alignment = Alignment(horizontal="right")
            cell.font = Font(name="微软雅黑", size=10, color=XL_RED_DARK)
        elif c_idx in [6, 7]:
            cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        else:
            cell.alignment = Alignment(horizontal="center", vertical="center")

rec_widths = [8, 12, 12, 10, 10, 55, 45]
for i, w in enumerate(rec_widths, 1):
    ws_rec.column_dimensions[get_column_letter(i)].width = w

ws_rec.freeze_panes = "A3"
ws_rec.auto_filter.ref = f"A2:G{2 + len(rec_data)}"

# ============= Sheet 3: 剔除名单 =============
ws_exclude = wb.create_sheet("剔除名单")

ws_exclude.merge_cells("A1:E1")
ws_exclude["A1"] = "二次筛选剔除名单及原因"
ws_exclude["A1"].font = Font(name="微软雅黑", size=14, bold=True, color=XL_WHITE)
ws_exclude["A1"].fill = PatternFill("solid", fgColor=XL_RED_DARK)
ws_exclude["A1"].alignment = Alignment(horizontal="center", vertical="center")
ws_exclude.row_dimensions[1].height = 30

ex_headers = ["代码", "名称", "最新价", "20日跌幅", "剔除原因"]
for col, h in enumerate(ex_headers, 1):
    cell = ws_exclude.cell(row=2, column=col, value=h)
    cell.font = Font(name="微软雅黑", bold=True, color=XL_WHITE)
    cell.fill = PatternFill("solid", fgColor=XL_PRIMARY)
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    cell.border = thin_border

exclude_data = [
    ["002320.SZ", "海峡股份", 6.00, -15.13, "前三季净利-32.11%，ROE仅2.96%，海南轮渡业务恢复缓慢"],
    ["300265.SZ", "通光线缆", 11.31, -17.75, "H1归母净利-1960万同比-210.81%，控股股东减持中，应收账款占比55%"],
    ["300131.SZ", "英唐智控", 13.44, -15.26, "H1归母净利-289万同比-109.42%，实控人质押高、有被动减持先例"],
    ["002272.SZ", "川润股份", 12.99, -23.63, "H1亏损3328万，ROE-2.26%，连续亏损，拟定增募资"],
    ["002455.SZ", "百川股份", 6.56, -15.25, "负债率77.29%，流动比率仅0.50，短期偿债压力大，2025年曾经亏损"],
    ["600589.SH", "大位科技", 6.83, -16.40, "H1亏损6974万，资产负债率85.62%，曾用名*ST榕泰，核心股东质押触发预警线"],
    ["002165.SZ", "红宝丽", 6.66, -17.98, "H1亏损847.94万同比-134.77%，环氧丙烷价格波动+大股东减持"],
    ["300818.SZ", "耐普矿机", 14.93, -18.10, "2026中报首亏，前三季营收-22.46%、净利-48.07%，矿机周期下行"],
    ["002161.SZ", "远望谷", 5.92, -15.91, "H1归母净利-0.96亿同比-233%，主业项目验收推迟，扣非亏损"],
]

for r_idx, row in enumerate(exclude_data, 3):
    for c_idx, val in enumerate(row, 1):
        cell = ws_exclude.cell(row=r_idx, column=c_idx, value=val)
        cell.border = thin_border
        cell.font = Font(name="微软雅黑", size=10)
        if c_idx in [3, 4]:
            cell.number_format = "0.00"
            cell.alignment = Alignment(horizontal="right")
        elif c_idx == 5:
            cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        else:
            cell.alignment = Alignment(horizontal="center", vertical="center")

ex_widths = [12, 12, 10, 10, 70]
for i, w in enumerate(ex_widths, 1):
    ws_exclude.column_dimensions[get_column_letter(i)].width = w

ws_exclude.freeze_panes = "A3"

# ============= Sheet 4: 说明 =============
ws_note = wb.create_sheet("说明")
notes = [
    ["筛选背景", "基于 stock_master DuckDB 最新交易日 2026-10-14，做低价（≤15元）超跌反弹（20日跌幅-15%~-35%）初选。"],
    ["", ""],
    ["初选条件", "1. 最新价 ≤ 15元；2. 20日涨跌幅 ∈ [-35%, -15%]；3. 近5日涨跌幅 ∈ [-5%, +15%]；4. 20日均成交额 ≥ 1000万元；5. 排除名称含银行/保险/证券/信托/期货/黄金的股票。"],
    ["", ""],
    ["二次筛选逻辑", "结合公开基本面信息，剔除以下类型：证监会立案/处罚、大股东被动减持或司法冻结、连续亏损或H1扣非为负、经营现金流显著恶化且负债率快速攀升、行业明显下行。"],
    ["", ""],
    ["数据局限", "当前 market.security 表 industry 字段全为空，special_treatment_status 全为 NULL，无法直接过滤行业和ST。本报告采用名称关键词过滤+人工排查。"],
    ["", ""],
    ["重要提示", "本报告仅供参考，不构成投资建议。10月底为三季报密集披露期，所有推荐标的均需在正式三季报披露后复核。旗滨集团因三季报与半年报数据存在明显冲突，暂列'数据冲突'待核实。"],
    ["", ""],
    ["生成时间", "2026-10-16"],
]

for r_idx, (k, v) in enumerate(notes, 1):
    ws_note.cell(row=r_idx, column=1, value=k).font = Font(name="微软雅黑", size=10, bold=True)
    ws_note.cell(row=r_idx, column=2, value=v).font = Font(name="微软雅黑", size=10)
    ws_note.cell(row=r_idx, column=2).alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

ws_note.column_dimensions["A"].width = 14
ws_note.column_dimensions["B"].width = 95

wb.save(OUTPUT_XLSX)
print(f"Saved: {OUTPUT_XLSX}")
