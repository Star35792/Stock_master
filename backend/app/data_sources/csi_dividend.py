"""Public CSI index-performance envelopes. No credentials, redirects or database access."""

from base64 import b64encode
from hashlib import sha256

import httpx

ENDPOINT = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
MAX_BYTES = 150_000


def fetch(request: dict) -> dict:
    params = {k: request[k] for k in ("indexCode", "startDate", "endDate")}
    if request != {"endpoint": ENDPOINT, **params} or params["indexCode"] not in (
        "H00922",
        "000922",
    ):
        raise ValueError("unexpected CSI request")
    with httpx.stream(
        "GET",
        ENDPOINT,
        params=params,
        timeout=20,
        trust_env=False,
        follow_redirects=False,
        headers={"Accept-Encoding": "identity"},
    ) as response:
        body = bytearray()
        for chunk in response.iter_bytes(chunk_size=16_384):
            body.extend(chunk[: MAX_BYTES + 1 - len(body)])
            if len(body) > MAX_BYTES:
                break  # Retain an auditable, bounded prefix of an oversized failed response.
        return dict(
            status=response.status_code,
            body_base64=b64encode(body).decode("ascii"),
            body_sha256=sha256(body).hexdigest(),
            truncated=len(body) > MAX_BYTES,
        )
