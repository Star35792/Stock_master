"""The bank driver must seal the original before deriving non-subscriptions."""

import pytest

from scripts.research import run_bank_stock as driver


@pytest.mark.parametrize("fault", ["none", "panel", "journal", "sidecar"])
def test_original_and_derivation_are_separate_and_checked_offline(monkeypatch, fault):
    base, study = driver.base, driver.study
    writes, summaries, audits = [], [], []
    rules = dict(tariff="huaxin", panel="sealed")
    original = dict(rules=rules)
    cfg = dict(disclosures={}, filing_provenance={})
    result, alternate = dict(bank=1), dict(bank=2)
    sidecar = dict(affected=2, completed=2)
    prefix, packed, body = "20261228-1830", "a"*64, "b"*64
    target = "20261228-1850"
    h, menus, market, enriched = object(), object(), object(), object()

    def read(*args):
        assert args == (prefix, packed, body)
        return original

    def prepare(*args):
        assert args == (menus, rules, market) and summaries == [original]
        return enriched, cfg

    def personal(*args, progress):
        assert args == (h, enriched, cfg, original)
        return result

    def recover(*args, progress):
        assert args == (result, h, enriched, study.Book, study.queues)
        assert audits == [result] and writes == [(target, "bank", result, 20_000_000)]
        return sidecar

    def audit(source, proof):
        assert proof is enriched and summaries[-1] is source
        if (
            (source is result and fault == "journal")
            or (source is alternate and fault == "sidecar")
        ):
            raise ValueError("bad journal")
        audits.append(source)
        return {}

    monkeypatch.setattr(driver, "load", read)
    monkeypatch.setattr(base.study, "load_market", lambda: h)
    monkeypatch.setattr(base.study.venue, "history", lambda x: x)
    monkeypatch.setattr(base, "prepare", lambda *_a, **_kw: (menus, {}))
    monkeypatch.setattr(base, "check_legacy", lambda *_a, **_kw: {})
    monkeypatch.setattr(base, "rules", lambda *_a: rules if fault != "panel" else {})
    monkeypatch.setattr(base.report, "summarize", summaries.append)
    monkeypatch.setattr(driver.projection, "load", lambda **_kw: (market, {}))
    monkeypatch.setattr(driver.projection, "prepare", prepare)
    monkeypatch.setattr(study, "personal", personal)
    monkeypatch.setattr(driver.journal, "audit", audit)
    monkeypatch.setattr(base, "_store", lambda *args: writes.append(args))
    monkeypatch.setattr(driver.scenario, "recover", recover)
    monkeypatch.setattr(base.rights, "apply", lambda *_a: alternate)
    if fault != "none":
        with pytest.raises(ValueError, match="changed base|bad journal"):
            driver.run(prefix, packed, body, store=target)
        assert [v[1] for v in writes] == (["bank"] if fault == "sidecar" else [])
        return
    assert driver.run(prefix, packed, body, store=target) == (result, sidecar)
    assert summaries == [original, result, alternate] and audits == [result, alternate]
    assert writes[-1] == (target, "bank-rights", sidecar, 5_000_000)
