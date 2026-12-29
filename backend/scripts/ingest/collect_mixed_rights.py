"""Post-event evidence for three follow-up rights issues. No public market writes."""

import argparse
import json
from datetime import date
from functools import partial

from scripts.ingest import collect_main_board_rights as base
from scripts.ingest.mixed_rights_contract import ACTIONS as ACTIONS, ISSUES, SOURCE_HASH, verify

ARCHIVE = base.Archive(
    ISSUES, SOURCE_HASH, "stock_mixed_rights_evidence_v1", "stock_mixed_rights_observation_v1",
    "cninfo_mixed_rights", "mixrights", 5_440_000, verify,
)


def validate(proof):
    """Only this set of three rights. For storage freshness use load_rights()."""
    base._validate(proof, ARCHIVE)


def load_rights() -> dict[tuple[str, date], base.Rights]:
    return base._load(ARCHIVE)


def collect(*, persist=False):
    return base._collect(
        ARCHIVE, persist=persist, capture=partial(base._capture, ARCHIVE), load=load_rights,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--store", action="store_true", help="append six reviewed raw PDF packets")
    print(json.dumps(collect(persist=parser.parse_args(argv).store), default=str, sort_keys=True))


if __name__ == "__main__":
    main()
