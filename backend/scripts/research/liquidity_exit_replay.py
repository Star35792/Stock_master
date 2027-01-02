"""Full portfolios with identical L opportunities and isolated changes to holding policy."""

import sys
from decimal import Context, localcontext

from scripts.research import liquidity_exit_inputs as source, liquidity_exit_rules as rules

sim, run = source.sim, source.run


def replay(prepared, original, width):
    tape, funds = prepared.tape, prepared.bridge.funds
    days = list(tape)
    ongoing = list(rules.books(funds, days))
    active, windows, proofs = [], [], []

    def needed(lo):
        if lo % run.BLOCK == 0:
            active[:] = ongoing + list(rules.books(funds, days[lo:lo+run.BLOCK]))
        return {s for _, a, _ in active for s in a.required()}

    for lo, chunk, batch in sim.batches(
        prepared.data, prepared.bridge, prepared.issuer, days, needed, width,
    ):
        proofs.append(batch.proof)
        for d in chunk:
            exposure = rules.frames(tape[d])
            market = batch.day(d)
            for _, a, seen in active:
                if a.setup.name in rules.ANCHORS:
                    a.step(market, exposure[a.setup.name])
                else:
                    sim.step(a, market, exposure, seen)
        failures = sum(bool(a.failure) for _, a, _ in active)
        print("portfolio", chunk[-1], "stopped", failures, flush=True)
        if (lo+len(chunk)) % run.BLOCK == 0:
            j = lo//run.BLOCK
            window = days[j*run.BLOCK:(j+1)*run.BLOCK]
            windows.append(sim.finish(
                active[len(ongoing):], window, rules, original["accounts"][j+1],
            ))
    full = sim.finish(ongoing, days, rules, original["accounts"][0])
    run.progress(full, rules.ARMS)
    return [full, *windows], proofs


def simulate(prepared, width=60):
    def context():
        return source.header(prepared, rules, sys.modules[__name__])

    original = sim.original()[0]
    guard = context()
    if (original["source"] != guard["source"]
            or sim.encode(original["factors"]) != sim.encode(guard["factors"])):
        raise ValueError("changed original tape")
    accounts, batches = replay(prepared, original, width)
    if guard != context():
        raise ValueError("contract changed in flight")
    return dict(
        **guard, part="accounts", tag=source.TAG, reference=sim.ORIGINAL,
        tariffs=original["tariffs"], batches=batches, accounts=accounts,
    )


def save(prepared, prefix):
    path = source.path_for(prefix, "accounts")
    if path.exists():
        raise FileExistsError(path)
    with localcontext(Context(prec=28)):
        return source.save(path, simulate(prepared))
