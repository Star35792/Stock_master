"""Immutable membership predicates for the reconciled historical exports only."""

from pathlib import Path

from app.database import lake_binding as lake, vendor_projection as vendor

CLOSE = vendor.TAG
CATCH = "20261121-094122-price-volume-catchup"
REFRESH = lake.TAG
DELISTED = "20261226-1755-delisted-daily-backfill"
DAILY = "/market/daily_bar"
ADJUSTMENT = "/market/adjustment_factor"
FACTOR = "/factor/factor_value"
FINANCIAL = "/fundamental/financial_statement"
RAW = CLOSE + "/raw/daily_bar"
EARLY = "20261024-selfevo3ext16" + FACTOR
NOV = "20261121-094227-factor-research" + FACTOR
LAYERS = (
    CLOSE + DAILY, CLOSE + ADJUSTMENT, CATCH + DAILY, DELISTED + DAILY,
    REFRESH + DAILY, REFRESH + ADJUSTMENT, REFRESH + FINANCIAL, EARLY,
    NOV, CATCH + FACTOR, RAW,
)
KEYS = {
    "daily": "symbol,trade_date,adjust_type",
    "adjustment": "symbol,trade_date,adjust_type,source_name,version",
    "december": "id",
}
CUTOFF = 1793075458745220


def sealed(data: Path, table: str) -> str:
    files = []
    for name, (size, sha) in sorted(lake.receipt(data)["files"].items()):
        if name.startswith(table.strip("/") + "/"):
            path = data / lake.GENERATION / "files" / name
            lake.verify(path, sha, size)
            files.append(path.absolute().as_posix())
    if not files:
        raise ValueError(f"missing sealed table {table}")
    return f"read_parquet({lake.sql_path(files)}, hive_partitioning=false)"


def subset(data, key):
    if key.endswith(DAILY):
        daily = sealed(data, DAILY)
        if key == CLOSE + DAILY:
            return f"(SELECT * FROM {daily} WHERE epoch_us(created_at)<=1793075191845320)"
        tail = sealed(data, "tail/daily_bar")
        query = f"(SELECT * FROM {daily} UNION ALL BY NAME SELECT * FROM {tail})"
        if key == CATCH + DAILY:
            return f"""(SELECT * FROM {query} WHERE id BETWEEN 68601869 AND 69159208
                        AND trade_date BETWEEN '2026-11-12' AND '2026-11-20')"""
        return f"(SELECT * FROM {query} WHERE id>=10259010)"
    if key.endswith(ADJUSTMENT):
        adj = sealed(data, ADJUSTMENT)
        if key == CLOSE + ADJUSTMENT:
            # Revisions refreshed timestamps and release membership as a batch.
            # Only residual exceptions require a separate prior row.
            return f"""(SELECT * REPLACE (
                CASE WHEN epoch_us(created_at)={CUTOFF} THEN NULL ELSE id END AS id,
                least(updated_at, make_timestamptz({CUTOFF})) AS updated_at,
                CASE WHEN epoch_us(updated_at)>{CUTOFF} THEN NULL ELSE release_id END AS release_id
                ) FROM {adj} WHERE epoch_us(created_at)<={CUTOFF})"""
        return f"(SELECT * FROM {adj} WHERE id>=21000391)"
    if key == REFRESH + FINANCIAL:
        return sealed(data, FINANCIAL)
    if key in (EARLY, NOV):
        time = 1792836655046354 if key == EARLY else 1795225350070999
        factors = sealed(data, FACTOR)
        return f"(SELECT * EXCLUDE(id) FROM {factors} WHERE epoch_us(created_at)={time})"
    if key == CATCH + FACTOR:
        return f"""(SELECT * FROM {sealed(data, FACTOR)}
            WHERE trade_date BETWEEN '2026-11-06' AND '2026-11-20'
            AND (run_id BETWEEN 1980 AND 1995 OR run_id BETWEEN 2062 AND 2077))"""
    raise ValueError(key)


PATCHES = {CLOSE + DAILY: "daily", CLOSE + ADJUSTMENT: "adjustment", DELISTED + DAILY: "december"}
EXCLUSIONS = {REFRESH + ADJUSTMENT: "refresh_skip", REFRESH + FINANCIAL: "financial_skip"}


def projection(data: Path, key: str, scans: dict[str, str]) -> str:
    if key not in LAYERS:
        raise ValueError(key)
    if key == RAW:
        return vendor.projection(data, scans)
    if key == REFRESH + DAILY:
        dec = projection(data, DELISTED + DAILY, scans)
        return f"(SELECT * FROM {dec} WHERE id<=69396333)"
    base = subset(data, key)
    if key in PATCHES:
        name = PATCHES[key]
        if name + "_skip" in scans:
            base = f"(SELECT * FROM {base} ANTI JOIN {scans[name + '_skip']} USING ({KEYS[name]}))"
        return f"(SELECT * FROM {base} UNION ALL SELECT * FROM {scans[name + '_prior']})"
    if key in EXCLUSIONS:
        return f"(SELECT x.* FROM {base} x ANTI JOIN {scans[EXCLUSIONS[key]]} y USING (id))"
    return base
