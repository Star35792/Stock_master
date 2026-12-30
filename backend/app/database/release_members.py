"""Physical donors for four fixed releases. No donor extends a logical input window."""

from pathlib import Path

from app.database import market_history, sealed_lake as seal

ROOT = Path("shared_lake/v5a")
READY = "a4808b5405f6b1d0f0aa36467f5c6553ab8c4b2360122a3a28acaba02f096220"
MARKER = ".shared-v5a"
HOLD = ".retiring-v5a"
RECEIPT = "shared-v5a-transition.json"
EARLY = "20261111-0215-data-close"
LATER = "20261111-0250-data-close"
IC = "20261022-181648/factor/factor_value"
RAW = EARLY + "/raw/daily_bar"
FACTOR = EARLY + "/factor/factor_value"
ADJUSTMENT = EARLY + "/market/adjustment_factor"
DONORS = {
    IC: "20261022-ic2y/factor/factor_value",
    RAW: LATER + "/raw/daily_bar",
    FACTOR: LATER + "/factor/factor_value",
    ADJUSTMENT: LATER + "/market/adjustment_factor",
}


def select_rows(key, source, tables):
    if key in (FACTOR, ADJUSTMENT):
        return source
    if key == RAW:
        # Only the 6,148 additional numbered rows belong exclusively to 0250.
        # Anonymous rows must still exist for a standalone read of the older layer.
        return f"(SELECT * FROM {source} WHERE id IS NULL OR id<=11275687)"
    if key != IC:
        raise ValueError("unknown historical projection")
    return f"""(
        SELECT f.symbol, f.trade_date, f.factor_name, m.factor_version,
               CASE WHEN x.symbol IS NULL THEN f.value ELSE x.value END AS "value",
               m.run_id, m.updated_at, m.created_at
        FROM {source} f
        JOIN {tables['ic_bounds']} b USING (symbol,factor_name)
        LEFT JOIN {tables['ic_exception']} x USING (symbol,factor_name,trade_date)
        CROSS JOIN {tables['ic_attributes']} m
        WHERE f.trade_date BETWEEN b.first_day AND b.last_day
          AND f.trade_date BETWEEN DATE '2025-11-03' AND DATE '2026-04-30'
    )"""


def projection(data, info, key):
    if (info["parent"] != market_history.READY or info["layers"].keys() != DONORS.keys()
            or set(info["sources"]) != set(DONORS.values())):
        raise ValueError("invalid historical generation")
    donor = DONORS[key]
    folder = data / "warm/exported" / donor
    item = info["sources"][donor]
    seal.verify_layer(folder, item, archived=False)
    source = seal.parquet(folder, item["files"])
    tables = seal.scans(data / ROOT, info) if key == IC else {}
    return select_rows(key, source, tables)


def marker(key):
    return f"{READY} {key}\n".encode()


def installed(data):
    return ((data / RECEIPT).exists() or (data / HOLD).exists()
            or any((data / "warm/exported" / k / MARKER).exists() for k in DONORS))


def binding(folder: Path, key: str):
    if key not in DONORS or len(folder.parents) < 5:
        raise ValueError("unexpected release binding")
    data = folder.parents[4]
    flag = folder / MARKER
    if not flag.exists() and not flag.is_symlink():
        if installed(data):
            raise ValueError("missing sealed release binding")
        return None
    if (flag.is_symlink() or folder != data / "warm/exported" / key
            or flag.read_bytes() != marker(key)):
        raise ValueError("invalid sealed release binding")
    info = seal.read(data / ROOT, READY)
    item = info["layers"][key]
    seal.verify_layer(folder, item, archived=True)
    query = projection(data, info, key)
    if seal.fingerprint(query) != item["projection"]:
        raise ValueError(f"changed release projection: {key}")
    return item, query


def active(data):
    if installed(data):
        for key in DONORS:
            if not binding(data / "warm/exported" / key, key):
                raise ValueError(f"incomplete sealed release: {key}")
        return READY
    return None
