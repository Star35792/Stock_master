from datetime import date, datetime, timedelta, timezone


def last_close() -> date:
    """Calendar cutoff only. The repository resolves actual SH sessions."""
    now = datetime.now(timezone(timedelta(hours=8)))
    return now.date() - timedelta(days=now.hour < 15)
