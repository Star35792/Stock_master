"""Bounded read of a public filing, never HTML or an uncontrolled redirect."""

import re
from urllib.parse import urlsplit

import httpx

from app.data_sources import annual_notices, annual_report_text

_MIRROR = re.compile(r"/pdf/H2_AN[0-9]{16,20}_1\.pdf")
_CN = re.compile(r"/finalpage/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]{8,16}\.PDF")
HOSTS = {
    "sse": ("static.sse.com.cn", annual_notices._SH_PATH, "https://www.sse.com.cn/"),
    "cs": (
        "epaper.cs.com.cn", re.compile(
            r"/zgzqb/images/(?:2025-04/30/B812/zqB81230|2024-04/27/B448/zqB44827)\.pdf"
        ),
        "https://epaper.cs.com.cn/",
    ),
    "sina": (
        "file.finance.sina.com.cn",
        re.compile(
            r"/211\.154\.219\.97:9494/MRGG/CNSESH_STOCK/"
            r"(?:2021/2021-4/2021-04-15/7048022|2024/2024-4/2024-04-27/10114047)\.PDF"
        ),
        "https://money.finance.sina.com.cn/",
    ),
    "stcn": (
        "epaper.stcn.com",
        re.compile(r"/att/202304/25/38a305b7-b0fc-450a-99df-925d31dd75ab\.pdf"),
        "https://epaper.stcn.com/",
    ),
    "szse": ("disc.static.szse.cn", annual_notices._SZ_PATH, "https://www.szse.cn/"),
    "eastmoney": ("pdf.dfcfw.com", _MIRROR, "https://data.eastmoney.com/"),
    "cninfo": ("static.cninfo.com.cn", _CN, "https://www.cninfo.com.cn/"),
}


class FilingError(ValueError):
    def __init__(self, reason, *, status=None):
        self.reason = reason
        self.status = status
        super().__init__(reason)


def check(source, url):
    host, pattern, referer = HOSTS[source]
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https" or parsed.netloc != host or parsed.query or parsed.fragment
        or not pattern.fullmatch(parsed.path) or f"https://{host}{parsed.path}" != url
    ):
        raise FilingError("invalid_issuer_url")
    return referer


def fetch(source, url):
    ref = check(source, url)
    limit = annual_report_text.MAX_BYTES
    headers = {"Referer": ref, "Accept-Encoding": "identity", "Accept": "application/pdf"}
    try:
        with httpx.stream(
            "GET", url, headers=headers, follow_redirects=False, timeout=25,
        ) as response:
            if response.status_code == 429:
                raise FilingError("rate_limited")
            if response.status_code == 404:
                raise FilingError("not_found")
            if response.status_code != 200 or str(response.url) != url:
                raise FilingError("http_error", status=response.status_code)
            if response.headers.get("content-encoding", "identity") != "identity":
                raise FilingError("invalid_encoding")
            length = response.headers.get("content-length")
            if length and (not re.fullmatch("[0-9]{1,10}", length) or int(length) > limit):
                raise FilingError("oversize")
            content = bytearray()
            for chunk in response.iter_raw(chunk_size=65_536):
                if len(content) + len(chunk) > limit:
                    raise FilingError("oversize")
                content.extend(chunk)
            if length and int(length) != len(content):
                raise FilingError("truncated")
            if not content.startswith(b"%PDF-") or b"%%EOF" not in content[-1024:]:
                raise FilingError("non_pdf")
            return bytes(content)
    except httpx.HTTPError:
        raise FilingError("transport_error") from None
