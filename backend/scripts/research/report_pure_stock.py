"""Verify known research archives offline and print their paired net results as JSON.

Use the median of paired differences. Endpoint medians are supplied separately
to make changes in the set of comparable accounts visible to the reader.
"""

import argparse
import json

from scripts.research import compare_pure_stock as compare, replay_pure_stock as replay

ARCHIVES = {
    "peer-switch": (
        "20261228-2255",
        "d0963bc514c5ee0ae37ba5a32397ba5adf3d058f028a9671a9b0cfda5a45d468",
        "cf535199cd7eaa0fb5afaee2f2172ba2e03511ad2eeedca99551e23c274ae021",
        "peer-switch-rights",
        "b68b4c36e45deaacfcc8378d09a75c782421ef2d96316a8f43bf95f643b3c4d9",
        "f1223b7848f664384150becf68f02c95b58ce8d67dc352d3c23058fda618d04c",
    ),
    "entry": (
        "20261228-2128",
        "bcbac39ca525ac4835aa67196e205c8fa7010998107bafce6251322853142754",
        "379ecb27dd99a33700dcf28dc842046f0ef6939c35aa4eb7b52b5299bbb9982c",
        "entry-rights",
        "7ea1849ed68929892dbe312f998df2d2f4a5e6d3a60779f47ba6792e0e8bc516",
        "61055f26aaaf7ceda3ec2f77d8ab5e3c19121b06b2f1829bc570823bb68c020f",
    ),
    "transition": (
        "20261228-2115",
        "c405279dec4286cc8c34eb01d1e66feae67bd15ff1d19f827744d8b85b1f6be1",
        "9147828b48ab0bbe0a7aaa95e1359da5f02e81a7fef7bb8cde60fe311ff01fd1",
        "transition-rights",
        "c995740b3bfc6baf72e39ddbcd1c74cae7903db83e0b745cf562c49324923650",
        "81903d3ba840d3fc14be3a720809dcada872a24b87adfa80180b80d49218a8e1",
    ),
    "disclosures": (
        "20261228-2052",
        "f2216198ef42b3fe935055cdc487cc9064107d4e730738140e907c0a9871e4d1",
        "ce156963c83f3841784a21d6ddb5259cb9da232405beb1b63d31b032fb6e067b",
        "disclosure-rights",
        "3a1d7ef759e521763f0af90ebac63339cc77ca0e1526c6bb5f7df80c55e82673",
        "5b6b7b03c199149374c3ea6b191d51ada8a48dd3846cb15d8cfdf1b7e3a8823d",
    ),
    "bank": (
        "20261228-1949",
        "9479ef3f792c883f300cb2666654143316bf24f0ec4c4a82c0eabd36687458c2",
        "2ed2d16a547fcf70af3c64e5768444d78d3eb7e2b2a6cc3a13128a462888960c",
        "bank-rights",
        "1f53d70db9b30bfea9430ec11a7f36de8d249a56a3daed7e60cf286210904311",
        "12356396a6d5111aa6ef7478b5a3178cf5baa73949f84dd1b7ca232874c30c83",
    ),
    "stock": (
        "20261228-1830",
        "a5b33b454db5fd4c73b55cf338668b9244a0e62778e6b2653bb3bdf245413020",
        "8fd6fe7869b1850861bb17370f001b3a69c52b933ab36ce29bf7df08311169d8",
        "rights",
        "126621e1f2e7676ea0810dca4eef566748a525a938d23ff031c2a5e910d884a1",
        "13eac8c7251ccaa39378cb020938d54739b46676fec99faec94d2b11c9c7263f",
    ),
}
METRICS = (
    "total", "cagr", "drawdown", "sharpe", "exposure", "turnover", "commission",
    "friction", "stock_gross", "tax", "pending_tax", "trades", "net",
)


def _open(prefix, suffix, packed, body):
    result = replay.archives._open(f"{prefix}-pure-{suffix}.json.gz", packed, body)
    if replay.archives._canonical(result) != body:
        raise ValueError("noncanonical research body")
    return result


def restore(study, *, non_subscription=False):
    if study not in ARCHIVES or type(non_subscription) is not bool:
        raise ValueError("unknown personal-fee study")
    prefix, packed, body, suffix, extra, logical = ARCHIVES[study]
    result = _open(prefix, study, packed, body)
    compare._contract(result)
    if non_subscription:
        sidecar = _open(prefix, suffix, extra, logical)
        result = replay.rights.apply(result, sidecar)
        compare._contract(result)
    return result


def _row(values):
    return dict(
        supplemental=values["supplemental"], stress=values["stress"], paired=values["paired"],
        sharpe_paired=values["sharpe_paired"], triple=values["triple"], tail_ok=values["tail_ok"],
        worst_drawdown=values["worst_drawdown"],
        baseline_worst_drawdown=values["baseline_worst_drawdown"],
        candidate={k: values["median_"+k] for k in METRICS},
        baseline={k: values["baseline_median_"+k] for k in METRICS},
        delta={k: values["median_"+k+"_delta"] for k in METRICS},
        exits=[values["sum_exit_"+k] for k in ("signals", "orders", "fills")],
        changed_executions=values["changed_executions"],
        changed_holdings=values["changed_holdings"],
        changed_trade_counts=values["changed_trade_counts"],
    )


def paired(report, interval, *, name=None, baseline=None):
    """Continuous and reset windows are intentionally separate. Preserve failures."""
    if type(interval) is not int or interval not in (20, 60):
        raise ValueError("unplanned account interval")
    for group, alternatives in report["comparisons"].items():
        if name is not None and name != group:
            continue
        for control, frequencies in alternatives.items():
            if baseline is not None and baseline != control:
                continue
            sample = frequencies[str(interval)]
            period = sample["continuous"]
            yield dict(
                name=group, baseline=control, common=len(period["common_sharpe_offsets"]),
                triple=period["common_triple"], passed=period["meets_three"],
                insufficient=period["insufficient"],
                settings=[_row(row) for row in period["by_settlement"]],
                resets=[dict(
                    start=w["start"], end=w["end"], common=len(w["common_sharpe_offsets"]),
                    passed=w["meets_three"], triple=w["common_triple"],
                    changes=[
                        [z["median_"+f+"_delta"] for f in ("total", "drawdown", "sharpe")]
                        for z in w["by_settlement"]
                    ],
                ) for w in sample["windows"]],
            )


def build(study, *, non_subscription=False, interval=60, name=None, baseline=None):
    accounts = restore(study, non_subscription=non_subscription)
    report = compare.summarize(accounts)
    rows = list(paired(report, interval, name=name, baseline=baseline))
    if not rows:
        raise ValueError("no preregistered pair matches this request")
    clock = accounts["continuous"]
    return dict(
        study=study, plan=accounts["plan"], start=clock["start"], end=clock["end"],
        interval=interval, non_subscription=non_subscription, capital=accounts["capital"],
        fees_sha256=compare.paired.PERSONAL_FEES, original_body=ARCHIVES[study][2],
        sidecar_body=ARCHIVES[study][5] if non_subscription else None,
        research_only=True, automatic_promotion=False, ex_post=True, pit_verified=False,
        continuous={k: v[str(interval)]["continuous"] for k, v in report["groups"].items()},
        comparisons=rows,
        **{k: report[k] for k in (
            "requested_primary", "primary_tested", "diagnostic_only",
            "signal_primary", "peer_scope_sha256",
        ) if k in report},
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", choices=tuple(ARCHIVES))
    parser.add_argument("--non-subscription", action="store_true")
    parser.add_argument("--interval", type=int, choices=(60, 20), default=60)
    parser.add_argument("--name")
    parser.add_argument("--baseline")
    print(json.dumps(replay.encoded(build(**vars(parser.parse_args()))), ensure_ascii=False))
