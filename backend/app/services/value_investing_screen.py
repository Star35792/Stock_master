"""Value-investing screen against the trusted layer and the warm research layer.

Where the evidence comes from
-----------------------------
* ``research.valuation_history`` (warm Parquet) — the daily PE/PB series and
  the total share count.  This dataset is a *research* observation: the rows
  for a past date were collected later, so ``pit_verified`` is false
  throughout.  It is used for the historical distribution of multiples, not
  as a trusted consumption layer.
* ``market.daily_bar`` / ``market.security`` (trusted layer) — the price on
  the screen date, the tradability and lifecycle facts, the industry label.
* ``ctrl.fundamental.financial_statement`` — disclosed net profit, operating
  cash flow and shareholders' equity from the complete control-plane series.

Why the price and the valuation history come from different places
------------------------------------------------------------------
The price is read from the trusted layer on the screen date, while the
multiple history stops at the last date the valuation sweep covered.  The
margin test does not need them on the same date: it compares the *current*
price with an intrinsic value built from the *current* trailing earnings and
a conservative multiple anchored on the stock's own history.  The current
price therefore enters as ``P`` and never as a historical PE observation.

Both dates are reported explicitly (``price_as_of`` /
``valuation_window_end``) so a reader can see how stale the distribution is.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

from app.config.settings import settings
from app.repositories.warm_layer import WarmLayerStore
from app.services.financial_sector import is_financial_industry
from app.services.price_value_freshness import report_freshness
from app.services.price_value_shortlist import PARAMETERS as SHORTLIST_PARAMETERS
from app.services.value_trap_trend import (
    NET_PROFIT_DECLINE_STREAK_SQL,
    REVENUE_DECLINE_STREAK_SQL,
)
from app.strategies.governance_veto import apply_governance_vetoes
from app.strategies.registry import (
    VALUE_INVESTING_NAME,
    params_from_values,
)
from app.strategies.value_investing import (
    ValueInvestingEvidence,
    ValueInvestingParams,
    screen,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")

#: Exchanges that must be present on the screen date.
REQUIRED_EXCHANGES = ("SH", "SZ", "BJ")

#: Trailing window used to build the historical multiple distribution.
VALUATION_HISTORY_LOOKBACK_DAYS = 1095

#: Number of trailing trading days used for the liquidity average.
LIQUIDITY_WINDOW = 20

#: Calendar days scanned backwards when looking for the liquidity window.
LIQUIDITY_LOOKBACK_DAYS = 60

CYCLICAL_INDUSTRY_TOKENS: tuple[str, ...] = tuple(
    SHORTLIST_PARAMETERS["cyclical_industry_tokens"]
)


class ValueInvestingScreenService:
    """Run the built-in value-investing screen and return the full report."""

    def __init__(self, *, warm_store: WarmLayerStore | None = None) -> None:
        self.warm_store = warm_store or WarmLayerStore()

    # ------------------------------------------------------------ helpers

    def _connect(self):
        store = self.warm_store
        base_tag = store.latest_release_tag
        if base_tag is None:
            raise ValueError("no warm-layer release is available for research reads")
        return store.connect(release_tag=base_tag, read_only=True, attach_control=True)

    def _definition(self, connection) -> tuple[str, str, ValueInvestingParams]:
        """Read the registered strategy definition back from the catalog.

        The catalog is the fact source for every locked parameter: the screen
        never takes the margin, the thresholds or the business-quality gate
        from its caller.  The active definition is the one with the highest
        version among the rows that are still active; superseded versions
        stay registered for audit but are never selected.
        """
        row = connection.execute(
            "SELECT name, version, required_margin, parameters, status, is_active "
            "FROM strategy.strategy_definition "
            "WHERE name = ? AND status = 'active' AND is_active "
            "ORDER BY version DESC LIMIT 1",
            [VALUE_INVESTING_NAME],
        ).fetchone()
        if row is None:
            raise ValueError(
                "the built-in value-investing strategy is not registered; run "
                "register_all_strategy_definitions() first"
            )
        name, version, margin, parameters, status, is_active = row
        if status != "active" or not is_active:
            raise ValueError(
                f"strategy definition {name}@{version} is not active "
                f"(status={status}, is_active={is_active})"
            )
        if margin is None:
            raise ValueError(
                f"strategy definition {name}@{version} has no required_margin"
            )
        if isinstance(parameters, str):
            # The native DuckDB handle returns a JSON column as text; the
            # SQLAlchemy handle would hand back a dict.
            parameters = json.loads(parameters) if parameters else {}
        params = params_from_values(margin, parameters)
        return name, version, params

    def _target_date(self, connection, *, as_of: date | None) -> date:
        """Return the last **completed** trading day of the screen.

        The screen date must be strictly before today in Shanghai time: the
        daily bar of the running session is a partial snapshot, and using it
        would compare a half-day price against a full-day valuation.
        """
        today = datetime.now(SHANGHAI).date()
        if as_of is not None:
            if as_of >= today:
                raise ValueError(
                    "as_of must be a completed trading day strictly before today"
                )
            return as_of
        row = connection.execute(
            """
            SELECT max(trade_date) FROM (
                SELECT trade_date FROM market.trading_calendar
                WHERE trade_date < ? AND exchange IN ('SH', 'SZ', 'BJ')
                GROUP BY trade_date
                HAVING count(DISTINCT exchange) = 3 AND bool_and(is_open IS TRUE)
            ) sessions
            WHERE trade_date IN (
                SELECT trade_date FROM market.daily_bar
                WHERE security_type = 'stock' AND adjust_type = 'none'
                  AND quality_status IN ('trusted', 'manual_fixed')
                  AND NOT is_suspect AND close > 0
            )
            """,
            [today],
        ).fetchone()
        if row is None or row[0] is None:
            raise ValueError("no completed trading day is available for the screen")
        return row[0]

    def _price_freshness(self, connection, *, target: date, now: datetime) -> dict:
        """Compare the latest available stock date with the session due at midnight."""
        today = now.astimezone(SHANGHAI).date()
        rows = connection.execute(
            """SELECT exchange, trade_date, is_open FROM market.trading_calendar
               WHERE trade_date BETWEEN ? AND ?""",
            [min(target, today - timedelta(days=32)), today],
        ).fetchall()
        calendar = [
            {"exchange": exchange, "trade_date": day, "is_open": opened}
            for exchange, day, opened in rows
        ]
        check = report_freshness(target_trade_date=target.isoformat(), now=now, calendar=calendar)
        # Only enumerate dates when the three exchanges agree. A partial
        # calendar cannot establish that there are no gaps.
        sessions: dict[date, set[str]] = defaultdict(set)
        invalid = set()
        for exchange, day, opened in rows:
            if target < day < today and exchange in REQUIRED_EXCHANGES:
                if opened is True:
                    sessions[day].add(exchange)
                else:
                    invalid.add(day)
        check["later_open_dates"] = sorted(
            day.isoformat() for day, venues in sessions.items()
            if len(venues) == len(REQUIRED_EXCHANGES) and day not in invalid
        )
        return check

    # ---------------------------------------------------------- evidence

    def _build_evidence(
        self,
        connection,
        *,
        target: date,
        params: ValueInvestingParams,
    ) -> tuple[list[ValueInvestingEvidence], dict[str, Any]]:
        """Collect one evidence bundle per security."""
        year = target.year
        annual_periods = (
            date(year - 3, 12, 31),
            date(year - 2, 12, 31),
            date(year - 1, 12, 31),
        )
        # The trend window needs one period more than the quality window:
        # three year-on-year changes require four annual reports.
        trend_periods = (
            date(year - 4, 12, 31),
            date(year - 3, 12, 31),
            date(year - 2, 12, 31),
            date(year - 1, 12, 31),
        )
        annual_dates = ", ".join(f"DATE '{period}'" for period in annual_periods)
        cumulative_periods = (
            date(year, 3, 31),
            date(year, 6, 30),
            date(year, 9, 30),
        )
        history_start = target - timedelta(days=VALUATION_HISTORY_LOOKBACK_DAYS)
        liquidity_start = target - timedelta(days=LIQUIDITY_LOOKBACK_DAYS)

        sql = f"""
        WITH
        bars AS (
            SELECT symbol, close, is_suspended
            FROM market.daily_bar
            WHERE trade_date = DATE '{target}'
              AND security_type = 'stock'
              AND adjust_type = 'none'
              AND quality_status IN ('trusted', 'manual_fixed')
              AND NOT is_suspect
            QUALIFY count(*) OVER (PARTITION BY symbol) = 1
        ),
        recent_dates AS (
            SELECT DISTINCT trade_date
            FROM market.trading_calendar
            WHERE trade_date > DATE '{liquidity_start}'
              AND trade_date <= DATE '{target}'
              AND is_open
            ORDER BY trade_date DESC
            LIMIT {LIQUIDITY_WINDOW}
        ),
        liquidity AS (
            SELECT d.symbol, sum(d.amount) AS amount_sum,
                   count(DISTINCT d.trade_date) AS observations
            FROM market.daily_bar d
            JOIN recent_dates r ON r.trade_date = d.trade_date
            WHERE d.adjust_type = 'none'
              AND d.security_type = 'stock'
              AND d.quality_status IN ('trusted', 'manual_fixed')
              AND NOT d.is_suspect
              AND d.amount > 0
            GROUP BY d.symbol
            HAVING count(*) = count(DISTINCT d.trade_date)
               AND max(d.trade_date) = DATE '{target}'
        ),
        valuation_history AS (
            SELECT symbol,
                   count(*) FILTER (WHERE pe_ttm > 0) AS pe_observations,
                   count(*) FILTER (WHERE pb_mrq > 0) AS pb_observations,
                   quantile_disc(pe_ttm, {params.anchor_quantile})
                       FILTER (WHERE pe_ttm > 0) AS pe_fair,
                   quantile_disc(pb_mrq, {params.anchor_quantile})
                       FILTER (WHERE pb_mrq > 0) AS pb_fair,
                   min(trade_date) AS window_start,
                   max(trade_date) AS window_end
            FROM research.valuation_history
            WHERE trade_date >= DATE '{history_start}'
              AND trade_date <= DATE '{target}'
            GROUP BY symbol
        ),
        valuation_latest AS (
            SELECT symbol, close, pe_ttm, pb_mrq, total_shares, trade_date
            FROM research.valuation_history
            WHERE trade_date <= DATE '{target}'
            QUALIFY row_number() OVER (
                PARTITION BY symbol ORDER BY trade_date DESC
            ) = 1
        ),
        statements AS (
            SELECT symbol, period_end, statement_type, report_date,
                   try_cast(json_extract_string(metrics,
                       '$.parent_holder_net_profit') AS DECIMAL(28,6)) AS net_profit,
                   try_cast(json_extract_string(metrics,
                       '$.operating_income') AS DECIMAL(28,6)) AS revenue,
                   try_cast(json_extract_string(metrics,
                       '$.act_cash_flow_net') AS DECIMAL(28,6)) AS operating_cash_flow,
                   try_cast(json_extract_string(metrics,
                       '$.holder_equity_total') AS DECIMAL(28,6)) AS equity,
                   try_cast(json_extract_string(metrics,
                       '$.assets_total') AS DECIMAL(28,6)) AS assets_total
            -- Read the control plane directly, not the warm-layer view.
            -- The warm view for this table is Parquet history plus the
            -- control-plane hot window, and the Parquet snapshot of the
            -- annual reports is lossy: it carries FY2024 and FY2025 for
            -- ~5,570 securities but FY2022 and FY2023 for barely a hundred,
            -- because those rows had already been slimmed out of the
            -- control plane when the export ran and were never restored
            -- there.  The union therefore drops the control-plane rows it
            -- thinks the Parquet already covers, which silently turned the
            -- "three-year" gates into two-year gates for 5,543 of 5,586
            -- securities.  The control plane holds the complete annual set
            -- (5,560 securities for each of FY2022..FY2025), so it is the
            -- authoritative source for the annual window.  The big tables
            -- (daily bars, valuation history) still come from the warm
            -- layer.
            FROM ctrl.fundamental.financial_statement
            -- Point in time: only statements that had been disclosed on the
            -- screen date may be used.  Without this the QUALIFY below would
            -- happily pick a revision published *after* the screen date.
            -- A statement with an unknown disclosure date is excluded rather
            -- than assumed to be old.
            WHERE report_date <= DATE '{target}'
              AND period_end <= DATE '{target}'
            QUALIFY row_number() OVER (
                PARTITION BY symbol, statement_type, period_end
                ORDER BY report_date DESC, id DESC
            ) = 1
        ),
        annual AS (
            SELECT symbol,
                   count(net_profit) FILTER (WHERE statement_type = 'income')
                       AS annual_periods_present,
                   CASE WHEN annual_periods_present = 3
                        THEN sum(net_profit) FILTER (WHERE statement_type = 'income')
                   END AS net_profit_3y,
                   CASE WHEN count(operating_cash_flow) FILTER (
                            WHERE statement_type = 'cash_flow') = 3
                        THEN sum(operating_cash_flow) FILTER (WHERE statement_type = 'cash_flow')
                   END AS ocf_3y,
                   count(equity) FILTER (WHERE statement_type = 'balance')
                       AS equity_periods_present,
                   sum(equity) FILTER (WHERE statement_type = 'balance') AS equity_sum
            FROM statements
            WHERE period_end IN ({annual_dates})
            GROUP BY symbol
        ),
        profit_history AS (
            -- At most twelve calendar quarters. Keep the latest disclosed
            -- income even if its TTM calculation lacks a prior-year input.
            SELECT symbol, list(struct_pack(
                       period_end := period_end, report_date := report_date, profit := net_profit
                   ) ORDER BY period_end DESC) AS periods
            FROM statements
            WHERE statement_type = 'income'
              AND period_end >= DATE '{year - 2}-01-01'
              AND month(period_end) IN (3, 6, 9, 12)
              AND period_end = last_day(period_end)
            GROUP BY symbol
        ),
        cumulative AS (
            SELECT symbol,
                   sum(net_profit) FILTER (
                       WHERE statement_type = 'income'
                         AND period_end = DATE '{annual_periods[2]}'
                   ) AS fiscal_year_net_profit,
                   max(period_end) FILTER (
                       WHERE statement_type = 'income'
                         AND period_end IN (
                             DATE '{cumulative_periods[0]}',
                             DATE '{cumulative_periods[1]}',
                             DATE '{cumulative_periods[2]}')
                         AND period_end <= DATE '{target}'
                   ) AS current_period_end
            FROM statements
            GROUP BY symbol
        ),
        current_cumulative AS (
            SELECT c.symbol, c.current_period_end, c.fiscal_year_net_profit,
                   s.net_profit AS current_cumulative_net_profit
            FROM cumulative c
            JOIN statements s
              ON s.symbol = c.symbol
             AND s.statement_type = 'income'
             AND s.period_end = c.current_period_end
            WHERE c.current_period_end IS NOT NULL
              AND c.fiscal_year_net_profit IS NOT NULL
        ),
        prior_cumulative AS (
            SELECT cc.symbol, cc.current_period_end, cc.current_cumulative_net_profit,
                   cc.fiscal_year_net_profit,
                   p.net_profit AS prior_cumulative_net_profit
            FROM current_cumulative cc
            JOIN statements p
              ON p.symbol = cc.symbol
             AND p.statement_type = 'income'
             AND p.period_end = (cc.current_period_end - INTERVAL 1 YEAR)
            WHERE p.net_profit IS NOT NULL
        ),
        ttm_profit AS (
            SELECT pc.symbol, pc.current_period_end,
                   pc.fiscal_year_net_profit
                     + pc.current_cumulative_net_profit
                     - pc.prior_cumulative_net_profit AS ttm_profit_value
            FROM prior_cumulative pc
        ),
        equity_latest AS (
            SELECT symbol, period_end AS equity_period_end, equity
            FROM statements
            WHERE statement_type = 'balance' AND equity IS NOT NULL
            QUALIFY row_number() OVER (
                PARTITION BY symbol ORDER BY period_end DESC
            ) = 1
        ),
        -- ------------------------------------------------------ trend window
        -- Four annual reports, so three year-on-year changes can be
        -- observed.  One extra year beyond the quality window: a trend
        -- needs a base period to measure the first change against.
        annual_revenue AS (
            SELECT symbol,
                   count(*) FILTER (WHERE revenue IS NOT NULL) AS revenue_periods_present,
                   max(revenue) FILTER (
                       WHERE period_end = DATE '{trend_periods[0]}') AS rev_base,
                   max(revenue) FILTER (
                       WHERE period_end = DATE '{trend_periods[1]}') AS rev_p1,
                   max(revenue) FILTER (
                       WHERE period_end = DATE '{trend_periods[2]}') AS rev_p2,
                   max(revenue) FILTER (
                       WHERE period_end = DATE '{trend_periods[3]}') AS rev_last
            FROM statements
            WHERE statement_type = 'income'
              AND period_end IN (
                  DATE '{trend_periods[0]}', DATE '{trend_periods[1]}',
                  DATE '{trend_periods[2]}', DATE '{trend_periods[3]}')
            GROUP BY symbol
        ),
        annual_profit_trend AS (
            SELECT symbol,
                   count(*) FILTER (WHERE net_profit IS NOT NULL)
                       AS profit_periods_present,
                   max(net_profit) FILTER (
                       WHERE period_end = DATE '{trend_periods[0]}') AS np_base,
                   max(net_profit) FILTER (
                       WHERE period_end = DATE '{trend_periods[1]}') AS np_p1,
                   max(net_profit) FILTER (
                       WHERE period_end = DATE '{trend_periods[2]}') AS np_p2,
                   max(net_profit) FILTER (
                       WHERE period_end = DATE '{trend_periods[3]}') AS np_last
            FROM statements
            WHERE statement_type = 'income'
              AND period_end IN (
                  DATE '{trend_periods[0]}', DATE '{trend_periods[1]}',
                  DATE '{trend_periods[2]}', DATE '{trend_periods[3]}')
            GROUP BY symbol
        ),
        annual_balance_trend AS (
            SELECT symbol,
                   max(assets_total) FILTER (
                       WHERE period_end = DATE '{trend_periods[0]}') AS assets_base,
                   max(equity) FILTER (
                       WHERE period_end = DATE '{trend_periods[0]}') AS equity_base,
                   max(assets_total) FILTER (
                       WHERE period_end = DATE '{trend_periods[3]}') AS assets_last,
                   max(equity) FILTER (
                       WHERE period_end = DATE '{trend_periods[3]}') AS equity_last
            FROM statements
            WHERE statement_type = 'balance'
              AND period_end IN (
                  DATE '{trend_periods[0]}', DATE '{trend_periods[1]}',
                  DATE '{trend_periods[2]}', DATE '{trend_periods[3]}')
            GROUP BY symbol
        ),
        trend AS (
            -- Value-trap evidence: is the business shrinking, and is the
            -- balance sheet levering up?  A decline streak counts backwards
            -- from the latest period, so "the last two years fell" is
            -- visible without inspecting the whole series.
            SELECT ar.symbol,
                   least(ar.revenue_periods_present, ap.profit_periods_present)
                       AS trend_periods_present,
                   ar.rev_base, ar.rev_last, ap.np_base, ap.np_last,
                   ab.assets_base, ab.equity_base, ab.assets_last, ab.equity_last,
                   -- The streak counts *observed* consecutive declines
                   -- backwards from the latest period; see
                   -- app.services.value_trap_trend for the semantics.
                   {REVENUE_DECLINE_STREAK_SQL} AS revenue_decline_streak,
                   {NET_PROFIT_DECLINE_STREAK_SQL} AS net_profit_decline_streak
            FROM annual_revenue ar
            JOIN annual_profit_trend ap ON ap.symbol = ar.symbol
            LEFT JOIN annual_balance_trend ab ON ab.symbol = ar.symbol
        ),
        -- ------------------------------------------------ business quality
        statement_disclosure AS (
            SELECT symbol, period_end, min(report_date) AS report_date
            FROM statements
            GROUP BY symbol, period_end
        ),
        indicator_periods AS (
            -- The indicator table keys a report by code ("2026-2" = the
            -- half-year ended 2026-06-30) and carries no disclosure date,
            -- so the code is translated into a period end and matched back
            -- to the statement that carries the real disclosure date.
            SELECT DISTINCT report,
                   substr(report, 1, 4) ||
                       CASE substr(report, 6, 1)
                           WHEN '1' THEN '-03-31'
                           WHEN '2' THEN '-06-30'
                           WHEN '3' THEN '-09-30'
                           WHEN '4' THEN '-12-31'
                       END AS period_end
            FROM fundamental.financial_indicator
        ),
        indicator_rows AS (
            SELECT fi.symbol, fi.indicator_name, fi.value, ip.period_end
            FROM fundamental.financial_indicator fi
            JOIN indicator_periods ip ON ip.report = fi.report
            JOIN statement_disclosure sd
              ON sd.symbol = fi.symbol
             AND sd.period_end = CAST(ip.period_end AS DATE)
            WHERE sd.report_date <= DATE '{target}'
              AND fi.indicator_name IN ('sale_gross_margin', 'assets_debt_ratio',
                  'calculate_parent_holder_net_profit_yoy_growth_ratio')
        ),
        indicator_pick AS (
            -- The window is per *indicator*: partitioning by symbol alone
            -- would keep exactly one indicator row per security and leave
            -- the others empty.
            SELECT symbol, indicator_name, value,
                   row_number() OVER (
                       PARTITION BY symbol, indicator_name ORDER BY period_end DESC
                   ) AS rn
            FROM indicator_rows
        ),
        indicator_latest AS (
            SELECT symbol,
                   max(CASE WHEN indicator_name = 'sale_gross_margin'
                            THEN value END) AS gross_margin,
                   max(CASE WHEN indicator_name = 'assets_debt_ratio'
                            THEN value END) AS debt_ratio,
                   max(CASE WHEN indicator_name =
                            'calculate_parent_holder_net_profit_yoy_growth_ratio'
                            THEN value END) AS profit_yoy
            FROM indicator_pick
            WHERE rn = 1
            GROUP BY symbol
        ),
        quality_base AS (
            SELECT s.symbol, s.industry, il.profit_yoy
            FROM market.security s
            LEFT JOIN indicator_latest il ON il.symbol = s.symbol
            WHERE s.security_type = 'stock'
        ),
        industry_quality AS (
            -- Self-built industry aggregates: the peer group's median return
            -- on equity and median profit growth.  A relative position, not
            -- an industry forecast.
            SELECT industry,
                   median(profit_yoy) FILTER (
                       WHERE profit_yoy IS NOT NULL AND abs(profit_yoy) < 500
                   ) AS industry_profit_yoy_median
            FROM quality_base
            WHERE industry IS NOT NULL
            GROUP BY industry
        ),
        dividends AS (
            -- Shareholder-return continuity: how many of the trailing five
            -- calendar years carried a cash dividend.
            SELECT symbol,
                   count(DISTINCT year(ex_date)) AS dividend_years_5y
            FROM market.corporate_action
            WHERE action_type = 'cash_dividend'
              AND ex_date IS NOT NULL
              AND ex_date > DATE '{target}' - INTERVAL 5 YEAR
              AND ex_date <= DATE '{target}'
            GROUP BY symbol
        )
        SELECT s.symbol, s.name, s.industry, s.list_date, s.delist_date,
               s.is_active, s.special_treatment_status AS security_treatment,
               b.close AS bar_close, b.is_suspended,
               l.amount_sum, l.observations AS liquidity_observations,
               vl.close AS valuation_close, vl.pe_ttm AS vendor_pe_ttm,
               vl.pb_mrq AS vendor_pb_mrq, vl.total_shares,
               vl.trade_date AS valuation_trade_date,
               vh.pe_observations, vh.pb_observations, vh.pe_fair, vh.pb_fair,
               vh.window_start, vh.window_end,
               t.ttm_profit_value, t.current_period_end AS ttm_period_end, ph.periods,
               a.net_profit_3y, a.ocf_3y, a.annual_periods_present,
               e.equity, e.equity_period_end,
               a.equity_sum, a.equity_periods_present, il.gross_margin, il.debt_ratio,
               iq.industry_profit_yoy_median,
               d.dividend_years_5y,
               tr.rev_base, tr.rev_last, tr.np_base, tr.np_last,
               tr.assets_base, tr.equity_base, tr.assets_last, tr.equity_last,
               tr.revenue_decline_streak, tr.net_profit_decline_streak,
               tr.trend_periods_present
        FROM market.security s
        LEFT JOIN bars b ON b.symbol = s.symbol
        LEFT JOIN liquidity l ON l.symbol = s.symbol
        LEFT JOIN valuation_history vh ON vh.symbol = s.symbol
        LEFT JOIN valuation_latest vl ON vl.symbol = s.symbol
        LEFT JOIN ttm_profit t ON t.symbol = s.symbol
        LEFT JOIN profit_history ph ON ph.symbol = s.symbol
        LEFT JOIN annual a ON a.symbol = s.symbol
        LEFT JOIN equity_latest e ON e.symbol = s.symbol
        LEFT JOIN indicator_latest il ON il.symbol = s.symbol
        LEFT JOIN industry_quality iq ON iq.industry = s.industry
        LEFT JOIN dividends d ON d.symbol = s.symbol
        LEFT JOIN trend tr ON tr.symbol = s.symbol
        WHERE s.security_type = 'stock'
        ORDER BY s.symbol
        """
        rows = connection.execute(sql).fetchall()
        columns = [description[0] for description in connection.description]
        records = [dict(zip(columns, row, strict=True)) for row in rows]

        # DuckDB division and POWER return DOUBLE even for a DECIMAL input.
        # Use the same Decimal ROE for the gate and its peer comparison.
        peer_roes: dict[str, list[Decimal]] = defaultdict(list)
        for record in records:
            profit, equity = record["net_profit_3y"], record["equity_sum"]
            roe = None
            if (
                profit is not None
                and record["equity_periods_present"] == 3
                and equity is not None
                and equity > 0
            ):
                roe = profit / equity  # sum(profit) / mean(equity) / 3
                if record["industry"]:
                    peer_roes[record["industry"]].append(roe)
            record["roe_3y"] = roe
        peer_medians = {industry: median(values) for industry, values in peer_roes.items()}

        evidence: list[ValueInvestingEvidence] = []
        for record in records:
            industry = record.get("industry")
            industry_text = industry.strip() if isinstance(industry, str) else None
            listed_days = None
            list_date = record.get("list_date")
            if list_date is not None:
                listed_days = (target - list_date).days
            evidence.append(
                ValueInvestingEvidence(
                    symbol=record["symbol"],
                    name=record.get("name"),
                    industry=industry_text,
                    close=_decimal(record.get("bar_close")),
                    total_shares=_decimal(record.get("total_shares")),
                    ttm_net_profit=_decimal(record.get("ttm_profit_value")),
                    ttm_period_end=record.get("ttm_period_end"),
                    net_profit_3y=_decimal(record.get("net_profit_3y")),
                    ocf_3y=_decimal(record.get("ocf_3y")),
                    equity=_decimal(record.get("equity")),
                    equity_period_end=record.get("equity_period_end"),
                    pe_fair=_decimal(record.get("pe_fair")),
                    pb_fair=_decimal(record.get("pb_fair")),
                    pe_observations=int(record.get("pe_observations") or 0),
                    pb_observations=int(record.get("pb_observations") or 0),
                    vendor_pe_ttm=_decimal(record.get("vendor_pe_ttm")),
                    vendor_pb_mrq=_decimal(record.get("vendor_pb_mrq")),
                    valuation_as_of=record["valuation_trade_date"],
                    quarterly_profit=_quarterly_profit(record["periods"]),
                    listed_days=listed_days,
                    amount_20d=(
                        record["amount_sum"] / LIQUIDITY_WINDOW
                        if record["liquidity_observations"] == LIQUIDITY_WINDOW else None
                    ),
                    is_suspended=record.get("is_suspended"),
                    special_treatment_status=(
                        record.get("security_treatment")
                        or record.get("bar_treatment")
                    ),
                    is_financial_sector=is_financial_industry(industry_text),
                    is_cyclic_industry=_is_cyclic(industry_text),
                    roe_3y=record["roe_3y"],
                    gross_margin=_decimal(record.get("gross_margin")),
                    debt_ratio=_decimal(record.get("debt_ratio")),
                    industry_roe_median=peer_medians.get(industry_text),
                    industry_profit_yoy_median=_decimal(
                        record.get("industry_profit_yoy_median")
                    ),
                    dividend_years_5y=(
                        None
                        if record.get("dividend_years_5y") is None
                        else int(record["dividend_years_5y"])
                    ),
                    annual_periods_present=(
                        None
                        if record.get("annual_periods_present") is None
                        else int(record["annual_periods_present"])
                    ),
                    equity_periods_present=(
                        None
                        if record.get("equity_periods_present") is None
                        else int(record["equity_periods_present"])
                    ),
                    revenue_cagr_3y=(
                        _cagr_3y(record["rev_base"], record["rev_last"])
                        if record["trend_periods_present"] == 4 else None
                    ),
                    net_profit_cagr_3y=(
                        _cagr_3y(record["np_base"], record["np_last"])
                        if record["trend_periods_present"] == 4 else None
                    ),
                    revenue_decline_streak=(
                        None
                        if record.get("revenue_decline_streak") is None
                        else int(record["revenue_decline_streak"])
                    ),
                    net_profit_decline_streak=(
                        None
                        if record.get("net_profit_decline_streak") is None
                        else int(record["net_profit_decline_streak"])
                    ),
                    debt_ratio_change_3y=_debt_ratio_change(
                        record["assets_base"], record["equity_base"],
                        record["assets_last"], record["equity_last"],
                    ),
                    trend_periods_present=(
                        None
                        if record.get("trend_periods_present") is None
                        else int(record["trend_periods_present"])
                    ),
                    notes=_notes(record, target),
                )
            )

        coverage = {
            "stock_close_count": sum(
                item.close is not None and item.close > 0 for item in evidence
            ),
            "valuation_older_count": sum(
                item.valuation_as_of is not None and item.valuation_as_of < target
                for item in evidence
            ),
            "valuation_missing_count": sum(item.valuation_as_of is None for item in evidence),
            "valuation_window_start": min(
                (record["window_start"] for record in records
                 if record.get("window_start")),
                default=None,
            ),
            "valuation_window_end": max(
                (record["window_end"] for record in records
                 if record.get("window_end")),
                default=None,
            ),
            "annual_periods": [period.isoformat() for period in annual_periods],
            "cumulative_periods": [
                period.isoformat() for period in cumulative_periods
            ],
        }
        return evidence, coverage

    # --------------------------------------------------------------- run

    def run(self, *, as_of: date | None = None) -> dict:
        """Run the screen and return the report."""
        connection = self._connect()
        try:
            name, version, params = self._definition(connection)
            target = self._target_date(connection, as_of=as_of)
            evidence, coverage = self._build_evidence(
                connection, target=target, params=params
            )
            # The fast date lookup only checks existence. The evidence query
            # also rejects duplicate bars and symbols outside the stock pool.
            if as_of is None and coverage.get("stock_close_count") == 0:
                raise ValueError(f"no unique trusted stock close on {target}")
            result = screen(evidence, params)
            freshness = (
                self._price_freshness(connection, target=target, now=datetime.now(SHANGHAI))
                if as_of is None else {"status": "historical"}
            )
        finally:
            connection.close()

        # Governance vetoes are a human research judgement layered on top of
        # the kernel result: the kernel still counts every quantitative pass,
        # and the veto is recorded separately so both facts stay visible.
        governance_as_of = datetime.now(SHANGHAI).date() if as_of is None else as_of
        result = apply_governance_vetoes(result, as_of_date=governance_as_of)
        if audit := result.get("growth_path_audit"):
            growth_symbols = set(audit["qualified_symbols"])
            audit["active_shortlist_count"] = sum(
                row["symbol"] in growth_symbols for row in result["active_shortlist"]
            )

        report = {
            **result,
            "strategy": name,
            "strategy_version": version,
            "kernel_version": result.get("kernel_version") or result.get("strategy"),
            "target_trade_date": target.isoformat(),
            "price_as_of": target.isoformat(),
            "governance_as_of": governance_as_of.isoformat(),
            "code_version": settings.app_code_version,
            "generated_at": datetime.now(SHANGHAI).isoformat(),
            "coverage": coverage,
            "quarterly_review": _quarterly_review(evidence),
        }
        stable = {key: value for key, value in report.items() if key != "generated_at"}
        report["snapshot_hash"] = sha256(
            json.dumps(
                stable, ensure_ascii=False, sort_keys=True, default=str
            ).encode()
        ).hexdigest()
        # This is a read-time check. It must not change the snapshot identity.
        report["price_freshness"] = freshness
        return report


def _quarterly_review(evidence: list[ValueInvestingEvidence]) -> dict:
    """Report counts across each issuer's latest disclosed period, grouped by date."""
    periods: dict[str, dict] = {}
    missing = 0
    for item in evidence:
        profit = item.quarterly_profit
        if not profit:
            missing += 1
            continue
        stats = periods.setdefault(profit["period_end"], {
            "count": 0, "quarter_declined": 0, "quarter_unavailable": 0,
            "cumulative_declined": 0, "cumulative_unavailable": 0,
            "quarter_declined_only": 0,
        })
        stats["count"] += 1
        for key in ("quarter", "cumulative"):
            stats[f"{key}_declined"] += profit[key]["declined"] is True
            stats[f"{key}_unavailable"] += profit[key]["declined"] is None
        stats["quarter_declined_only"] += (
            profit["quarter"]["declined"] is True and profit["cumulative"]["declined"] is False
        )
    return {
        "periods": dict(sorted(periods.items())),
        "latest_period_end": max(periods, default=None),
        "missing_period_count": missing,
    }


def _profit_comparison(current: Decimal | None, prior: Decimal | None) -> dict:
    known = current is not None and prior is not None
    return {
        "current": current,
        "prior": prior,
        "yoy": (current - prior) / prior if known and prior > 0 else None,
        "declined": current < prior if known else None,
        "reason": "missing" if not known else "nonpositive_base" if prior <= 0 else None,
    }


def _quarterly_profit(periods: list[dict] | None) -> dict | None:
    """Separate year-to-date profit from the latest standalone calendar quarter."""
    if not periods:
        return None
    by_end = {entry["period_end"]: entry for entry in periods}
    latest = max(by_end)
    previous = {6: (3, 31), 9: (6, 30), 12: (9, 30)}.get(latest.month)
    sources = {}

    def profit(day: date) -> Decimal | None:
        row = by_end.get(day)
        sources[day.isoformat()] = row["report_date"].isoformat() if row else None
        return row["profit"] if row else None

    def amounts(year: int) -> tuple[Decimal | None, Decimal | None]:
        total = profit(latest.replace(year=year))
        if previous is None:  # Q1 has no preceding year-to-date figure.
            return total, total
        prior = profit(date(year, *previous))
        return total, total - prior if total is not None and prior is not None else None

    ytd, quarter = amounts(latest.year)
    prior_ytd, prior_quarter = amounts(latest.year - 1)
    return {
        "period_end": latest.isoformat(),
        "report_dates": sources,
        "cumulative": _profit_comparison(ytd, prior_ytd),
        "quarter": _profit_comparison(quarter, prior_quarter),
    }


def _cagr_3y(base: Decimal | None, last: Decimal | None) -> Decimal | None:
    if base is None or last is None or base <= 0 or last <= 0:
        return None
    # Guard digits keep exact cubes at the inclusive 12% and 15% boundaries.
    with localcontext() as ctx:
        ctx.prec = 64
        rate = (last / base) ** (Decimal(1) / 3) - 1
        ctx.prec = 40
        return +rate


def _debt_ratio_change(
    assets_base: Decimal | None, equity_base: Decimal | None,
    assets_last: Decimal | None, equity_last: Decimal | None,
) -> Decimal | None:
    if (
        assets_base is None or assets_last is None or assets_base <= 0 or assets_last <= 0
        or equity_base is None or equity_last is None
    ):
        return None
    # Change in (1 - equity / assets), with one division after exact products.
    with localcontext() as ctx:
        ctx.prec = 64
        return (equity_base * assets_last - equity_last * assets_base) / (
            assets_base * assets_last
        )


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        number = Decimal(str(value))
    except Exception:  # noqa: BLE001 - any unusable value blocks the row
        return None
    return number if number.is_finite() else None


def _is_cyclic(industry: str | None) -> bool:
    if not industry:
        return False
    return any(token in industry for token in CYCLICAL_INDUSTRY_TOKENS)


def _notes(record: dict[str, Any], target: date) -> tuple[str, ...]:
    notes: list[str] = []
    if record.get("annual_periods_present") not in (None, 3):
        notes.append("annual_periods_incomplete")
    if record.get("liquidity_observations") not in (None, LIQUIDITY_WINDOW):
        notes.append("liquidity_window_incomplete")
    valuation_date = record.get("valuation_trade_date")
    if valuation_date is not None and valuation_date != target:
        notes.append("valuation_snapshot_older_than_price_date")
    return tuple(notes)
