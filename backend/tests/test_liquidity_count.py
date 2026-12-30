"""A half list and a same-size tail are participation checks, never optimized schedules."""

from collections import Counter
from itertools import product

import pytest

from scripts.research import liquidity_count as diagnostic
from tests.test_liquidity_factors import example

study = diagnostic.previous


@pytest.mark.parametrize("pool", study.POOLS)
def test_both_half_alternations_and_all_legal_tail_lengths(pool):
    groups = study.select(*example())
    start = groups["L"+pool]
    dynamic = groups["M"+pool+"T"]
    for n in range(len(start.queue)+1):
        source = start._replace(queue=start.queue[:n])
        for k in range(n+1):
            signal = dynamic._replace(queue=source.queue[:k])
            tail = source.queue[-k:] if k else ()
            for i in (0, 1, 5, 240):
                arms = diagnostic.controls(i, source, signal, pool)
                a, b = (arms["H"+pool+str(j)].queue for j in (0, 1))
                assert len(a)+len(b) == n
                assert len(a) == n//2 + (n % 2 if not i % 2 else 0)
                assert a == source.queue[:len(a)] and b == source.queue[:len(b)]
                assert arms["Z"+pool].queue == tail
                assert len(tail) == k
    with pytest.raises(ValueError, match="different participation"):
        diagnostic.controls(0, start, dynamic._replace(queue=start.queue[-1:]), pool)


def test_diagnostic_only_reads_one_day_and_original_ranks():
    full, reduced, rows = example()
    frames = study.select(full, reduced, rows)
    tape, coverage, proof = diagnostic.diagnostic({full.day: frames})
    expected = diagnostic.ANCHORS+diagnostic.ARMS+diagnostic.DYNAMIC
    assert tuple(tape[full.day]) == expected
    assert coverage["H0"]+coverage["H1"] == coverage["L"] == 3
    assert coverage["HN0"]+coverage["HN1"] == coverage["LN"] == 2
    assert coverage["ZN"] == 0 and coverage["Z"] == 1
    assert coverage["overlap_T"] == 0 and coverage["different_T"] == 1
    assert len(proof) == 64
    assert len(diagnostic.PAIRS) == len(set(diagnostic.PAIRS)) == 12


def test_match_all_prior_dynamic_accounts_before_removing_redundant_copies():
    sim = diagnostic.sim
    meta = dict(start="2021-02-01", end="2021-02-02", sessions=2, calendar_sha256="fixture")
    rows = [dict(name=n, supplemental=sup, fee=f, offset=i, audit=Counter(bought=0))
            for n, sup, f, i in product(
                diagnostic.DYNAMIC, (False, True), sim.book.FEES, sim.run.OFFSETS,
            )]
    earlier = {"accounts": [{**meta, "accounts": rows}]}
    different = [{**meta, "accounts": rows[:-1]+[rows[-1] | {"audit": {}}]}]
    with pytest.raises(ValueError, match="dynamic count"):
        diagnostic.check_dynamic(different, earlier)
    retained = {"name": "Z"}
    clean = [{**meta, "accounts": [*reversed(rows), retained]}]
    diagnostic.check_dynamic(clean, earlier)
    assert clean[0]["accounts"] == [retained]
    assert len(clean[0]["dynamic_sha256"]) == 64
    assert len(earlier["accounts"][0]["accounts"]) == 240
