---
doc_type: evidence
status: snapshot
as_of: 2026-12-28
note: 仅核对缺口成因。所引材料各有证据截止日，未核实到的独立报表保持缺失。
---

# 年报三表尚缺的 21 个公司财年

[来源与导入](source-ingestion-policy.md) · [质量检查](quality-validation-and-repair.md) · [使用边界](../research/20261228-1723-pure-stock-disclosures.md)

年末仍在上市期内的沪深主板证券按公司和财年计数。2016–2025 财年预期 29,766 键。东财批量三表和 F10 合在一起覆盖 29,745 键。F10 从最初缺少业绩摘要的 1,297 键中取回 1,276 套三表，含 158 套与批量三表重叠的记录，净补 1,118 套。这两个入口算一个供应商。此处的“覆盖”只说明取到三表，不保证字段完整、金额相符、未修订或在历史决策时可用。

1,030 条 F10 请求全部有成功回执，原始内容共 42,377,794 字节，三个表各 1,276 条。没有把空响应补成零值。通过 `scripts.ingest.collect_annual_missing.load()` 重算，未取回三表的有序主键 SHA-256 为 `912fd0caa653baa7bb91365fc9defa40b189b1f2341467f5e0c346c76b85beb1`，补采观察值 SHA-256 为 `166264a10ee5e519b697b4b52bdbd3bc3792a4733303d9ae04e1c02f0e11eeb7`。

## 逐家公司核查

以下为公开材料复核，不能将网页数字、事后退市决定、迟至多年后的风险提示写入当时的回测信号。16 家存在未按时披露、未完成编制或未达到法定披露要求的证据，4 家涉及吸收合并，1 家在已退市公司栏目找回年报全文。日期只适用于所列证据。发生合并或延期都不能证明后来始终没有单独披露。

| 证券 | 财年 | 可验证事实与来源 |
| --- | ---: | --- |
| 000038.SZ 深大通 | 2022 | [2026-04-15 主办券商报告](https://xinsanban.eastmoney.com/Article/NoticeContent?id=AN202604151821239231&pageIndex=1)仍列明未披露。[摘牌决定](https://www.szse.cn/disclosure/notice/company/t20230711_601697.html) |
| 000040.SZ 东旭蓝天 | 2024 | [2026-04-29 公司公告](https://vip.stock.finance.sina.com.cn/corp/view/vCB_AllBulletinDetail.php?id=12273152&stockid=000040)仍列明未披露。[摘牌公告](https://static.cninfo.com.cn/finalpage/2025-04-30/1223405429.PDF) |
| 000622.SZ 恒立实业 | 2024 | [湖南证监局处罚决定](https://www.csrc.gov.cn/hunan/c104482/c7584896/content.shtml)及[2026-08-19 山西证券公告](https://xinsanban.eastmoney.com/Article/NoticeContent?id=AN202608191828160345)支持未披露。 |
| 000627.SZ 天茂 | 2024 | [主动退市](https://static.cninfo.com.cn/finalpage/2025-09-29/1224686427.PDF)后，[2026-08-28 公司公告](https://xinsanban.eastmoney.com/Article/NoticeContent?id=AN202608281828618263)说明编制尚未完成。 |
| 000662.SZ 天夏智慧 | 2020 | [2022-11-23 广发证券报告](https://money.finance.sina.com.cn/corp/view/vCB_AllBulletinDetail.php?id=8684418&stockid=000662)说明从该财年起未披露。 |
| 000780.SZ 平庄能源 | 2021 | [深交所公告](https://www.szse.cn/www/disclosure/notice/company/t20220120_590745.html)记载龙源电力吸收合并，2022-01-24 终止上市。独立年报待核。 |
| 000976.SZ 华铁股份 | 2023 | [2026-08-24 公司公告](https://xinsanban.eastmoney.com/Article/NoticeContent?id=AN202608241828360105)仍称编制未完成。[摘牌公告](https://static.cninfo.com.cn/finalpage/2024-08-27/1220989424.PDF) |
| 002002.SZ 鸿达兴业 | 2023 | [2025-06-11 公告第 5 页](https://static.cninfo.com.cn/finalpage/2025-06-11/1223847657.PDF#page=5)和[2026-11-30 受托管理报告](https://xinsanban.eastmoney.com/Article/NoticeContent?id=AN202611301832217514&pageIndex=1)均说明未披露。 |
| 002013.SZ 中航机电 | 2022 | [换股摘牌公告](https://static.cninfo.com.cn/finalpage/2023-03-17/1216135998.PDF)记载中航电子吸收合并，2023-03-17 摘牌。独立年报待核。 |
| 002499.SZ 科林环保 | 2022 | [2026-08-21 西南证券风险提示](https://xinsanban.eastmoney.com/Article/NoticeContent?id=AN202608211828264060)第 4 项仍列明未披露。 |
| 002731.SZ 萃华珠宝 | 2025 | [2026-11-13 摘牌公告第 2 页](https://disc.static.szse.cn/download/disc/disk03/finalpage/2026-11-13/f0878011-459d-4e1b-88c4-4f50876ae48f.PDF#page=2)记载未能按规定披露过半数董事保证的合格年报。 |
| 600090.SH 同济堂 | 2021 | [上交所监管材料](https://www.sse.com.cn/disclosure/credibility/supervision/measures/focus/c/10107770/files/16e8ccc4577d410891dfba7e2a691af0.pdf)及[2023-08-30 公司公告](https://pdf.dfcfw.com/pdf/H2_AN202308301596846247_1.pdf?1693424020000.pdf=)指向未披露。 |
| 600145.SH 新亿 | 2021 | [2022-11-28 国泰君安公告](https://file.finance.sina.com.cn/211.154.219.97%3A9494/MRGG/SBGG/2022/2022-11/2022-11-28/8690773.PDF)仍列明未披露。 |
| 600146.SH 商赢环球 | 2021 | [上交所监管材料](https://www.sse.com.cn/disclosure/credibility/supervision/measures/focus/c/10107748/files/8f60b5e2db23462e84d9ef368cb683ac.pdf)及[2026-04-09 兴业证券公告](https://pdf.dfcfw.com/pdf/H2_AN202604091821093769_1.pdf?1775758570000.pdf=)指向未披露。 |
| 600247.SH 成城 | 2020 | [上交所已退市公司目录](https://www.sse.com.cn/services/information/delisting/)证券代码为横线。按文件路径和标题找到 [2021-07-01 年报全文](https://www.sse.com.cn/services/information/delisting/c/600247_20210701_3.pdf)，第 2 页载明无法表示意见，第 52 页起为财务报告。另见[审计报告](https://www.sse.com.cn/services/information/delisting/c/600247_20210701_4.pdf)。 |
| 600260.SH 凯乐科技 | 2022 | [2023-04-28 申万宏源公告](https://pdf.dfcfw.com/pdf/H2_AN202304281586047409_1.pdf)将未按期披露年报列为调整转让频次的原因。 |
| 600317.SH 营口港 | 2020 | [上交所终止上市公告](https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20210125_80467332.shtml)记载因吸收合并于 2021-01-29 终止上市。[辽港股份募集说明书第 92 页](https://static.sse.com.cn/disclosure/bond/announcement/company/c/new/2024-01-09/240486_20240109_4WMY.pdf#page=92)证实经审计合并报表存在，独立年报公开日待核。 |
| 600705.SH 中航产融 | 2024 | [2025-04-30 公司公告](https://static.cninfo.com.cn/finalpage/2025-04-30/1223420813.PDF)说明无法按期披露，[2025-07-16 中信建投报告](https://pdf.dfcfw.com/pdf/H2_AN202507161710047175_1.pdf?1752688977000.pdf=)确认仍未报。 |
| 600837.SH 海通证券 | 2024 | [上交所公告](https://www.sse.com.cn/disclosure/announcement/listing/stock/c/c_20250226_10773005.shtml)记载因吸收合并于 2025-03-04 终止上市。[国泰海通募集书第 110 页](https://static.sse.com.cn/bond/bridge2/disclosure/announcement/c/202607/319c76_20260729_CRE6.pdf#page=110)引述经审计合并财务报表，不能由此推断独立年报已经公开。 |
| 600898.SH 国美通讯 | 2024 | [2026-08-26 公司公告](https://pdf.dfcfw.com/pdf/H2_AN202608261828474012_1.pdf?1787759166000.pdf=)仍列明未披露。 |
| 601028.SH 玉龙股份 | 2024 | 退市后[更名为山东鑫升矿业](https://file.finance.sina.com.cn/211.154.219.97%3A9494/MRGG/SBGG/2025/2025-7/2025-07-31/11271080.PDF)，[2026-04-29 公司公告](https://pdf.dfcfw.com/pdf/H2_AN202604291821738257_1.pdf?1777477573000.pdf=)仍列明未披露。 |

## 处理结论

成城由专项脚本 `scripts.ingest.collect_unlisted_annual` 保存上交所原始目录第 2、3 页（批次 29740、29741）与全文（29744）。离线复核 185 页、2,832,992 字节、原件 SHA-256 `48ef30f2bb8210d3e07308d614c249ea50ebac838321fc5503255d68e170a173`。审计出具日 2021-06-29 早于公告日，两者分开。人民币元口径合并资产负债表第 56–59 页，资产 962,754,093.38，负债 1,119,069,685.82，股东权益 −156,315,592.44。第 62–64 页归母净利润 −92,215,963.25。第 66–69 页经营现金净额 1,113,674.51，筹资净额与汇兑影响原栏空白，保留缺失。该件仅供审计，本次本机收件晚于回测期。

东财仍缺 21 套，独立档案补到 1 套，另外 20 套未取得可核的上市公司独立年报。不同渠道分别计数。不改 29,766 的分母，不删除对应公司的历史价格，不拿合并方、事后修订值或半年报替代。若以后取得独立报告，须核对证券、报告期、审计意见、合并范围、货币单位、首次公告日和修订链，先按新证据留存后重新核对，不覆写当时的缺失标记。
