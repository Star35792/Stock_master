"""SQL evidence for source-reported limits on a trusted unadjusted stock bar."""

# The selected raw row is the provenance key. Matching the business key and
# the actual bar guards against stale or invalid pointers and changed quotes.
REPORTED_LIMITS_JOIN = """
    LEFT JOIN raw.daily_bar r ON r.id=b.selected_raw_id
        AND r.symbol=b.symbol AND r.trade_date=b.trade_date AND r.adjust_type=b.adjust_type
        AND r.security_type=b.security_type
        AND r.open=b.open AND r.high=b.high AND r.low=b.low AND r.close=b.close
        AND r.volume IS NOT DISTINCT FROM b.volume AND r.amount IS NOT DISTINCT FROM b.amount
        AND r.limit_down>0 AND r.limit_up>r.limit_down
        AND r.limit_down<=b.low AND b.low<=least(b.open,b.close)
        AND greatest(b.open,b.close)<=b.high AND b.high<=r.limit_up
"""

TRUSTED_STOCK_BAR = """
    b.security_type='stock' AND b.adjust_type='none'
    AND b.quality_status='trusted' AND b.is_suspect IS NOT TRUE
"""
