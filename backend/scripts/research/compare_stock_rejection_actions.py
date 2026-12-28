"""Study ordering and exposure separately when training rejects a selection."""

from dataclasses import replace
from decimal import Decimal

from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
)
from scripts.research.dynamic_stock_universe import SelectionPath, _RankBufferStrategy, rank_day


def _fade(path, day, previous_pass, step):
    """Use fractions of the last accepted targets. No new ranking or model while exiting."""
    if step >= 3:
        ref.exit_targets(path, day)
    elif previous_pass:
        if path.previous != {s.symbol for s in previous_pass}:
            raise ValueError("fade must use the last accepted targets")
        path.signals.extend(
            replace(s, signal_date=day, target_weight=s.target_weight * (3 - step) / 3)
            for s in previous_pass
        )


def action_paths(con, windows, decisions):
    """Replay two rank buffers and three rejection responses against the 30% comparator."""
    options = dict(top_n=windows[0].config["top_n"], allowed_security_types={"stock"})
    strict = MultiFactorStrategy(**options)
    buffered = _RankBufferStrategy(**options)
    paths = {
        key: SelectionPath() for key in (
            "plain", "reject_keep40", "keep40", "exit", "hold", "fade",
        )
    }
    step = 0
    previous_pass = []
    for window, info in zip(windows, decisions, strict=True):
        fallback = study.rejected(info)
        if fallback and window.specs != ref.BALANCED:
            raise ValueError("unexpected rejection ranking")
        for day in window.dates:
            ranking = rank_day(con, window.specs, day, strict)
            scale = study.SCALE if fallback else Decimal(1)
            ref.append_targets(strict, paths["plain"], ranking, scale=scale)
            ref.append_targets(buffered, paths["keep40"], ranking, scale=scale)
            ref.append_targets(
                buffered if fallback else strict, paths["reject_keep40"], ranking, scale=scale,
            )
            if fallback:
                # No new command for hold. Outstanding orders stay with the engine.
                step += 1
                ref.exit_targets(paths["exit"], day)
                _fade(paths["fade"], day, previous_pass, step)
            else:
                step = 0
                start = len(paths["fade"].signals)
                for name in ("exit", "hold", "fade"):
                    ref.append_targets(strict, paths[name], ranking)
                previous_pass = [s for s in paths["fade"].signals[start:] if s.target_weight > 0]
    return paths, {}


if __name__ == "__main__":
    study.main(action_paths)
