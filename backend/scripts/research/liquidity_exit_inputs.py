"""Bind the already registered liquidity entry tape to the original research data and cash book."""

import gzip
import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Context, localcontext
from pathlib import Path
from typing import NamedTuple

from scripts.research import liquidity_replay as sim

run, screen, book = sim.run, sim.screen, sim.book
PLAN = "20261230-0124-liquidity-exit-plan.md"
PLAN_SHA = "ba9335b5ea40e3836d05ed4e40c96132d5f319b621040ce953827edaca0089ec"
TAG = "liquidity-exit"
VERSION = "liquidity_exit_1"


class Inputs(NamedTuple):
    data: Path
    tape: dict
    bridge: run.ExecutionTape
    issuer: object
    source: dict
    signature: dict
    factors: dict


def identity(*modules):
    import sys

    guard = sim.registration(sys.modules[__name__])
    for module in modules:
        path = Path(module.__file__)
        guard["code"][path.name] = sim.sha(path)
    return guard


def prepare():
    """Build only original B, L and ML inputs. Do not tune or replace the entry population."""
    with localcontext(Context(prec=28)):
        data = Path("data").resolve(strict=True)
        run.study.verify_plan()
        guard = identity()
        original = sim.original()[0]
        source = screen.sealed(data)
        if source != original["source"]:
            raise ValueError("different reference market")
        print("verified original and plan", PLAN_SHA, flush=True)
        with ThreadPoolExecutor(max_workers=1) as workers:
            service = workers.submit(run.study.load_market)
            tape, facts = run.panel.build(data)
            funds = service.result()
        issuer = run.study.distribution.load_distribution()
        if (sim.encode(facts) != sim.encode(original["factors"])
                or run.breadth(tape) != original["coverage"]
                or funds.evidence_sha256 != original["fund_receipts"]
                or issuer.sha256 != original["issuer"]
                or list(funds.days[-len(tape):]) != list(tape)
                or identity() != guard or screen.sealed(data) != source):
            raise ValueError("different original signal, cash terms or calendar")
        bridge = run.ExecutionTape(
            {d: ([(p.symbol, p.industry) for p in c.queue],) for d, c in tape.items()},
            funds, run.venue.fund.bands(funds),
        )
        print("prepared", facts["signals"], len(tape), flush=True)
        return Inputs(data, tape, bridge, issuer, source, guard, facts)


def header(prepared, *modules):
    if (identity() != prepared.signature or screen.sealed(prepared.data) != prepared.source
            or list(prepared.tape) != list(prepared.bridge.funds.days[-run.venue.SAMPLE:])):
        raise ValueError("changed input or code")
    return dict(
        **identity(*modules), version=VERSION, research_only=True, automatic_promotion=False,
        snapshot=131, source=prepared.source, original=sim.ORIGINAL, factors=prepared.factors,
        issuer=prepared.issuer.sha256, fund_receipts=prepared.bridge.funds.evidence_sha256,
        initial=book.ledger.INITIAL,
    )


def path_for(prefix, part):
    if (not re.fullmatch(r"\d{8}-\d{4}", prefix) or part not in ("accounts", "events")):
        raise ValueError("invalid research artifact")
    return run.FOLDER / f"{prefix}-{TAG}-{part}.json.gz"


def save(path, payload):
    if (path.parent != run.FOLDER or path.name != path_for(
        path.name[:13], payload["part"],
    ).name or not payload["research_only"] or payload["automatic_promotion"]):
        raise ValueError("invalid research contract")
    raw = sim.encode(payload)
    blob = gzip.compress(raw, compresslevel=6, mtime=0)
    if len(blob) > run.LIMIT:
        raise ValueError("oversize receipt")
    with path.open("xb") as out:
        out.write(blob)
    if gzip.decompress(path.read_bytes()) != raw:
        raise ValueError("receipt readback failed")
    result = sim.sha(path)
    print(path.name, len(blob), result, flush=True)
    return result
