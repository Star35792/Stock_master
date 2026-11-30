"""Archive the Bank of China's published benchmark rates for a bounded study."""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal
from hashlib import sha256
from html import unescape
from urllib.parse import urljoin

import httpx

from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.ingest.collect_510300_research_evidence import store

INDEX = "https://www.boc.cn/fimarkets/lilv/fd31/"
SOURCE = "bank_of_china_mainland"
DATASET = "boc_cny_deposit_benchmark"
START, END = date(2012, 7, 6), date(2025, 5, 20)
RATE_TITLE = "人民币存款利率表"
LINK = re.compile(
    r'href="(\./\d{6}/t\d+_\d+\.html)"[^>]*>\s*' + RATE_TITLE + r"(\d{4}-\d{2}-\d{2})"
)


def page(client: httpx.Client, url: str) -> tuple[str, str]:
    response = client.get(url)
    response.raise_for_status()
    if len(response.content) > 150_000:
        raise ValueError("rate page exceeds the collection bound")
    return response.content.decode("utf-8"), sha256(response.content).hexdigest()


def cells(html: str) -> list[list[str]]:
    return [["".join(unescape(re.sub(r"<[^>]+>", "", cell)).split())
             for cell in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", row, re.I | re.S)]
            for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, re.I | re.S)]


def read_table(html: str) -> dict[str, str]:
    rows = [row for row in cells(html) if len(row) == 2]
    if not rows or not rows[0][1].startswith("年利率") or "%" not in rows[0][1]:
        raise ValueError("expected an annual rate in percent")
    start = next(i for i, row in enumerate(rows) if row[0] == "1.整存整取")
    end = next(i for i, row in enumerate(rows) if row[0].startswith("2.零存整取"))
    demand_labels = {"（一）活期", "（一）活期存款"}
    fields = {
        "demand_pct": [rate for name, rate in rows[:start] if name in demand_labels],
        "three_month_pct": [rate for name, rate in rows[start + 1:end] if name == "三个月"],
        "one_year_pct": [rate for name, rate in rows[start + 1:end] if name == "一年"],
    }
    if any(len(values) != 1 or not 0 <= Decimal(values[0]) <= 10 for values in fields.values()):
        raise ValueError("missing, ambiguous or invalid mainland retail rates")
    return {key: values[0] for key, values in fields.items()}


def capture(client: httpx.Client) -> tuple[list[dict], list[dict], str]:
    index, index_sha = page(client, INDEX)
    discovered = {(date.fromisoformat(label), path) for path, label in LINK.findall(index)}
    links = sorted((effective, path) for effective, path in discovered if START <= effective <= END)
    dates = [effective for effective, _ in links]
    if len(links) != 14 or dates != sorted(set(dates)) or (dates[0], dates[-1]) != (START, END):
        raise ValueError("incomplete or ambiguous official mainland rate index")
    evidence, quotes = [], []
    for effective, path in links:
        url = urljoin(INDEX, path)
        html, digest = page(client, url)
        title = RATE_TITLE + str(effective)
        tables = re.findall(r"<table\b.*?</table>", html, re.I | re.S)
        if f"<title>{title}</title>" not in html or len(tables) != 1:
            raise ValueError(f"unexpected mainland rate table on {effective}")
        item = {"url": url, "effective_on": str(effective), "response_sha256": digest}
        evidence.append({**item, "listed_title": title, "table_html": tables[0]})
        quotes.append({**item, **read_table(tables[0])})
    return evidence, quotes, index_sha


def main() -> None:
    with httpx.Client(timeout=15) as client:
        evidence, quotes, index_sha = capture(client)
    from app.database.session import SessionLocal

    with duckdb_write_lock(timeout_seconds=10), SessionLocal.begin() as db:
        receipt = store(
            db, SOURCE, INDEX, [{"index_response_sha256": index_sha}, *evidence],
            dataset=DATASET, start=START, end=END, symbol="CNY", batch_prefix="boc_rates",
        )
    print(json.dumps({"source": SOURCE, "index_url": INDEX, "index_sha256": index_sha,
                      "raw_snapshot_id": receipt["id"], "raw_batch_id": receipt["batch_id"],
                      "raw_snapshot_sha256": receipt["sha256"], "quotes": quotes}, indent=2))


if __name__ == "__main__":
    main()
