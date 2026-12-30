"""Exact membership of two early, independently addressable 2026 releases."""

from pathlib import Path

from app.database import sealed_lake as seal

ROOT = Path("shared_lake/v4b")
READY = "39d80839bcd4350f3eb8f6d3c52eb8d5469682f85382557d38746c7ce01bdb75"
MARKER = ".shared-v4b"
RAW = "20261021-1800/raw/daily_bar"
MARKET = "20261021-1800/market/daily_bar"
FACTOR = "20261024-selfevo-seg2022/factor/factor_value"
EXTENDED = "20261024-selfevo-seg2022-ext16/factor/factor_value"
DEPENDENCIES = {RAW: MARKET, FACTOR: EXTENDED}
REPEATS = "(17,18,21,23,27)"
MAX_ID = 10_995_458


def original_receipts(data: Path):
    from app.database import shared_lake, version_members

    original = shared_lake.binding(data / "warm/exported" / version_members.RAW)
    if not original:
        raise ValueError("missing October raw evidence")
    return f"""(SELECT * FROM {original[1]} WHERE id<={MAX_ID}
                AND batch_id<>25 AND batch_id NOT IN {REPEATS})"""


def _payload():
    # Source 5619 used spaced JSON and omitted trailing zeros. The other vendor
    # emitted compact IEEE number tokens. Only the text renderer sees doubles.
    def token(name):
        return f"""rtrim(rtrim(m."{name}"::VARCHAR,'0'),'.')"""

    return f"""CASE WHEN t.batch_id=5619 THEN
        ('{{"close_price": '||{token("close")}||', "date_ms": '||
        (epoch_ms(m.trade_date)-28800000)::VARCHAR||', "high_price": '||{token("high")}||
        ', "low_price": '||{token("low")}||', "open_price": '||{token("open")}||
        ', "turnover": '||m.amount::BIGINT::VARCHAR||', "volume": '||
        m.volume::BIGINT::VARCHAR||'}}')::JSON
        ELSE to_json(struct_pack(thscode:=m.symbol, currency:='CNY', "interval":='1d',
            adjusted:='none', date_ms:=epoch_ms(m.trade_date)-28800000,
            open_price:=m.open::DOUBLE, high_price:=m.high::DOUBLE, low_price:=m.low::DOUBLE,
            close_price:=m.close::DOUBLE, volume:=m.volume::DOUBLE, turnover:=m.amount::DOUBLE))
        END"""


def _fields(row_id, payload, row_hash):
    return f"""{row_id} AS id, t.batch_id, m.source_name, t.source_type,
               t.source_priority, m.symbol, m.symbol AS raw_symbol, m.security_type,
               m.trade_date, m.adjust_type, m.open, m.high, m.low, m.close,
               NULL::DECIMAL(18,4) AS pre_close, NULL::DECIMAL(18,4) AS change_amount,
               NULL::DECIMAL(12,6) AS pct_change, m.volume, m.amount,
               NULL::DECIMAL(12,6) AS turnover_rate, NULL::DECIMAL(12,6) AS amplitude,
               {payload} AS raw_payload, {row_hash} AS row_hash, t.imported_at,
               NULL::DECIMAL(18,4) AS limit_up, NULL::DECIMAL(18,4) AS limit_down,
               t.is_suspended, NULL::VARCHAR AS special_treatment_status"""


def raw_projection(market, old, tables):
    """Only the same immutable release may provide the selected common columns."""
    header = tables["capture_headers"]
    template = tables["capture_members"]
    rest = tables["raw_residue"]
    repeated = "CASE WHEN t.batch_id=25 THEN x.origin_25 ELSE x.ordinal+t.first_id END"
    digest = "coalesce(lower(hex(t.row_hash)), sha256(raw_payload::VARCHAR))"
    return f"""(
        SELECT {_fields("m.selected_raw_id", "NULL::JSON", "NULL::VARCHAR")}
        FROM {market} m JOIN {header} t ON t.batch_id=25
             AND m.selected_raw_id BETWEEN t.first_id AND t.last_id
        UNION ALL
        SELECT {_fields(repeated, "NULL::JSON", "NULL::VARCHAR")}
        FROM {market} m JOIN {template} x ON m.selected_raw_id=x.id
        JOIN {header} t ON t.batch_id<>25 OR x.origin_25 IS NOT NULL
        UNION ALL
        SELECT {_fields("m.selected_raw_id", _payload(), digest)}
        FROM {market} m JOIN {tables["vendor_members"]} t ON m.selected_raw_id=t.id
        UNION ALL SELECT * REPLACE (lower(hex(row_hash)) AS row_hash) FROM {rest}
        UNION ALL
        SELECT r.* REPLACE (d.id AS id, d.batch_id AS batch_id, d.imported_at AS imported_at,
                            lower(hex(r.row_hash)) AS row_hash)
        FROM {rest} r JOIN {tables["residue_copies"]} d ON r.id=d.origin
        UNION ALL SELECT * FROM {old}
    )"""


def projection(data, info, key):
    from app.database import shared_lake

    if info["parent"] != shared_lake.READY:
        raise ValueError("changed parent generation")
    folder = data / "warm/exported" / DEPENDENCIES[key]
    item = info["sources"][DEPENDENCIES[key]]
    seal.verify_layer(folder, item, archived=False)
    source = seal.parquet(folder, item["files"])
    tables = seal.scans(data / ROOT, info)
    if key == FACTOR:
        return f"""(SELECT f.symbol,f.trade_date,m.factor_name,m.factor_version,f.value,
                   m.run_id,m.updated_at,m.created_at
            FROM {source} f JOIN {tables["factor_members"]} m
              ON f.factor_name=m.factor_name AND f.factor_version=m.factor_version)"""
    return raw_projection(source, original_receipts(data), tables)


def marker(key):
    return f"{READY} {key}\n".encode()


def binding(folder: Path, key: str):
    flag = folder / MARKER
    if len(folder.parents) < 5 or key not in DEPENDENCIES:
        raise ValueError("unexpected legacy binding")
    data = folder.parents[4]
    if not flag.exists():
        if transitioning(data):
            raise ValueError("missing historical layer binding")
        return None
    if (flag.is_symlink() or folder != data / "warm/exported" / key
            or flag.read_bytes() != marker(key)):
        raise ValueError("invalid historical layer binding")
    info = seal.read(data / ROOT, READY)
    layer = info["layers"][key]
    seal.verify_layer(folder, layer, archived=True)
    sql = projection(data, info, key)
    if seal.fingerprint(sql) != layer["projection"]:
        raise ValueError(f"changed historical projection: {key}")
    return layer, sql


def transitioning(data):
    return (data / "shared-v4b-transition.json").exists() or (data / ".retiring-v4b").exists()


def active(data):
    root = data / "warm/exported"
    if transitioning(data) or any((root / key / MARKER).exists() for key in DEPENDENCIES):
        for key in DEPENDENCIES:
            if not binding(root / key, key):
                raise ValueError(f"incomplete historical release: {key}")
        return READY
    return None
