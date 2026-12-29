"""Derive only verified non-subscriptions from a sealed, personal-rate pure-stock replay."""

from dataclasses import asdict
from decimal import Context, DecimalException, Inexact, localcontext

from scripts.research import (
    bank_stock_policy as banks,
    compare_pure_stock as comparison,
    disclosed_stock_policy as disclosures,
    pure_entry_portfolio as entry,
    pure_peer_switch as peers,
    pure_stock_positions as positions,
    pure_stock_selection as selection,
    pure_stock_signals as signals,
    pure_transition_policy as transition,
    replay_mixed_policy_rights as policy,
)

first, replay, digest = policy.first, policy.replay, policy.digest


def _rules(original):
    comparison._contract(original)
    rules = original["rules"]
    if rules.get("positions", positions.VERSION) != positions.VERSION:
        raise ValueError("different pure-stock position policy")
    if "signals" in rules or "signal_plan" in rules:
        exits = signals.contract()
        if original.get("version") == disclosures.VERSION:
            exits.update(disclosures.contract())
        elif original.get("version") == banks.VERSION:
            exits.update(banks.contract())
        elif original.get("version") == transition.VERSION:
            exits.update(transition.contract())
        elif original.get("version") == entry.VERSION:
            exits.update(entry.contract())
        elif original.get("version") == peers.VERSION:
            exits.update(peers.contract())
        if (
            rules["signals"] != signals.VERSION or rules["signal_plan"] != signals.PLAN
            or digest(rules["exits"]) != digest({k: exits[k] for k in rules["exits"]})
        ):
            raise ValueError("different pure-stock exit policy")
    return rules


def _panel(days, h, menus):
    # Old ranks and the lagged membership are inputs to decisions but are not
    # part of Close.evidence. Reconstruct both from the same verified calendar.
    if list(menus) != days:
        raise ValueError("changed pure-stock menu calendar")
    closes = {}
    for i, day in enumerate(days):
        menu = menus[day]
        previous = None if i < 20 else frozenset(p.symbol for p in closes[days[i-20]]["income"])
        if (
            menu.day != day or menu.old != first.ranks._stocks(*h.tape[day])["old"]
            or menu.previous != previous or type(menu.previous) is not type(previous)
        ):
            raise ValueError("misaligned pure-stock menu, old rank or income history")
        closes[day] = menu.close
    return selection.evidence(days, closes)


def _live(original, h, days, menus, book_class):
    h.verify()
    if original.get("version") in (
        disclosures.VERSION, banks.VERSION, transition.VERSION, entry.VERSION,
    ):
        if original["version"] == banks.VERSION:
            from scripts.research import replay_bank_stock as study
        elif original["version"] == transition.VERSION:
            from scripts.research import replay_pure_transition as study
        elif original["version"] == entry.VERSION:
            from scripts.research import replay_pure_entry as study
        else:
            from scripts.research import replay_disclosed_stock as study

        if (
            book_class is not study.Book
            or digest(study.evidence(menus)) != original["rules"]["disclosures_sha256"]
        ):
            raise ValueError("unmatched issuer report evidence or policy")
    distribution = first.distribution.load_distribution()
    if (
        h.days[-len(days):] != days or digest(h.proof) != digest(original["data"])
        or h.funds.sha256 != h.proof["funds"]
        or digest(asdict(distribution)) != digest(original["issuer"])
        or book_class.tariffs != first.orders.HUAXIN
        or not callable(getattr(book_class, "rights_prefix", None))
        or digest(_panel(days, h, menus)) != original["rules"]["panel_sha256"]
    ):
        raise ValueError("unmatched pure-stock market, price proof, account or panel")
    proofs = policy.issuer.load_rights()
    replay.rights._checked(proofs)
    return distribution, proofs


def _check_accounts(original, groups, rows=None):
    """The shared rights ledger allows ETFs. Every source and derived account here is stock only."""
    with localcontext(Context(prec=256)) as ctx:
        ctx.traps[Inexact] = True
        if rows is None:
            windows = [original["continuous"], *original["windows"]]
            comparison._check_scenario(windows, None)
            for window in windows:
                comparison._index(window, original["names"])
        else:
            dates = (dates for group in groups for dates, *_ in group)
            for ds, link in zip(dates, rows, strict=True):
                comparison._values(link["outcome"], (ds[-1]-ds[0]).days)


def recover(original, h, menus, book_class, queues, *, progress=None):
    """Return a JSON sidecar for replay_mixed_policy_rights.apply without changing the original.

    The caller authenticates the source archive. Both twins use the supplied
    policy and compare its extra state via rights_prefix immediately before
    the first blocked open. No later or unsupported interruption is imputed.
    """
    try:
        if original.get("version") == peers.VERSION:
            from scripts.research import replay_pure_peer as study

            if book_class is not study.Book or queues is not study.queues:
                raise ValueError("unmatched peer book or queues")
        days = h.days[-replay.venue.SAMPLE:]
        with localcontext(Context(prec=28)):
            names, rules = tuple(original["names"]), _rules(original)
            body = policy.archive._canonical(original)
            args = original, days, rules, original["version"], names, body
            contract = policy._contract(*args)
            groups = policy._targets(original, days, names)
            _check_accounts(original, groups)
            distribution, proofs = _live(original, h, days, menus, book_class)
            rows, batches = [], []
            if any(groups):
                rows, batches = replay._replay(
                    h, groups, distribution, proofs, original["batches"], progress,
                    names=names, book_class=book_class, extra_stocks=menus, queues=queues,
                )
            if (
                (distribution, proofs) != _live(original, h, days, menus, book_class)
                or policy._contract(*args) != contract
            ):
                raise ValueError("changed pure-stock evidence during replay")
            rows = policy._encoded(rows)
            _check_accounts(original, groups, rows)
            return policy._report(
                original, days, groups, proofs, policy._encoded(batches), rows, body, contract,
            )
    except (AttributeError, DecimalException, KeyError, TypeError) as exc:
        raise ValueError("incomplete pure-stock rights or account evidence") from exc
