"""The two logical tables that can live in a control-plane Parquet archive."""

from sqlalchemy import text
from sqlalchemy.engine import Connection

FACTOR = "factor.factor_value"
STATUS = "market.security_status_event"
KEYS = {
    FACTOR: ("symbol", "trade_date", "factor_name", "factor_version"),
    STATUS: ("symbol", "trade_date", "status", "source_name"),
}


def write_table(conn: Connection, logical: str) -> str:
    """Old and test databases still have ordinary tables. Never write to a view."""
    if logical not in KEYS:
        raise ValueError(logical)
    if conn.dialect.name == "duckdb" and conn.scalar(
        text(
            "SELECT count(*) FROM duckdb_views() WHERE database_name=current_database() "
            "AND schema_name || '.' || view_name = :logical"
        ),
        {"logical": logical},
    ):
        return logical + "_hot"
    return logical
