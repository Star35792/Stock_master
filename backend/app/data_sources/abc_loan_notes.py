"""Public Agricultural Bank A-share annual reports for the independent OCI audit."""

from dataclasses import dataclass
from hashlib import sha256

import httpx

from app.data_sources import issuer_filing as pdf

SYMBOL = "601288.SH"
MAX_BYTES = 20_000_000


@dataclass(frozen=True, slots=True)
class Edition:
    day: str
    summary: str
    article: str
    directory: str
    page: str
    document: str
    size: int
    pages: int
    digest: str

    def _link(self, tail):
        return (
            "https://www.abchina.com/" + self.directory
            + "/investor_relations/announcements/a-announcement/"
            + self.document[2:8] + "/" + tail
        )

    @property
    def url(self):
        return self._link(self.document+".pdf")

    @property
    def referrer(self):
        return self._link(self.page+".htm")


# SHA-256 from comparison with the individual, same-day A-share CNINFO report.
# The investor-relations annual report download pages also contain later editions.
EDITIONS = {
    2021: Edition(
        "2022-03-31", "1212749886", "1212749887", "cn/AboutABC", "t20220330_2128391",
        "P020220330688380818468", 14283924, 437,
        "34d601a0daa8e8c9e6a0f615b9fa534b6e851c0053e60f41bf704e7874f468f4",
    ),
    2022: Edition(
        "2023-03-31", "1216276173", "1216275777", "cn/aboutabc", "t20230330_2252578",
        "P020230330702019092913", 14201784, 434,
        "b63b1f257b9e4cc7ba5c392fc6404b3c743129400b02895813698d580d71973f",
    ),
    2023: Edition(
        "2024-03-29", "1219445733", "1219445723", "cn/AboutABC", "t20240328_2405005",
        "P020240329472462605540", 6950718, 440,
        "e357e20edeabcf3f9a468f31d2415fa8a6b121f7fe25d96e5b87d6666aa957b4",
    ),
    2024: Edition(
        "2025-03-29", "1222943088", "1222943086", "cn/aboutABC", "t20250328_2441924",
        "P020250328664333719487", 4988663, 424,
        "377c245794096c5dc60bc70b64bf78add24eb17b838219dfc82fc466991ecce2",
    ),
    2025: Edition(
        "2026-03-31", "1225056224", "1225056196", "cn/AboutABC", "t20260330_2565887",
        "P020260330728125729905", 5038004, 418,
        "9353f9a05d9cdf19cabef785e4c633fbd29ab63e7933dcd3c472ca02bc691d83",
    ),
}


def verify_payload(original, year):
    edition = EDITIONS[year]
    if (
        not isinstance(original, bytes) or len(original) != edition.size
        or sha256(original).hexdigest() != edition.digest
        or not original.startswith(b"%PDF-") or b"%%EOF" not in original[-1024:]
    ):
        raise pdf.FilingError("unconfirmed_public_copy")


def fetch(year):
    item = EDITIONS[year]
    headers = {
        "Referer": item.referrer, "Accept-Encoding": "identity", "Accept": "application/pdf",
        "User-Agent": "Stock-Master/1.0 (annual-report evidence)",
    }
    try:
        with httpx.stream(
            "GET", item.url, headers=headers, timeout=35, follow_redirects=False,
        ) as response:
            if response.status_code != 200 or str(response.url) != item.url:
                raise pdf.FilingError(f"http_{response.status_code}")
            if response.headers.get("content-encoding", "identity") != "identity":
                raise pdf.FilingError("invalid_encoding")
            length = response.headers.get("content-length")
            if length is not None and length != str(item.size):
                raise pdf.FilingError("changed_length")
            data = bytearray()
            for chunk in response.iter_raw(chunk_size=65536):
                if len(data)+len(chunk) > min(item.size, MAX_BYTES):
                    raise pdf.FilingError("oversize")
                data.extend(chunk)
            body = bytes(data)
            verify_payload(body, year)
            return body
    except httpx.HTTPError:
        raise pdf.FilingError("network_error") from None
