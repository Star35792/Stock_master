"""研究资格门槛必须 fail-closed，且每项门槛可单独验证。"""

from __future__ import annotations

import importlib.util
import json
import runpy
import sys
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[2] / "scripts" / "research_qualification_gate.py"
DEFAULT_ARTIFACT = (
    Path(__file__).resolve().parents[1]
    / "data"
    / "backtests"
    / "20261226-1527-stock-replay.json"
)


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("research_qualification_gate", GATE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses 解析延迟注解时需要能从 sys.modules 找回本模块
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def qualified_artifact():
    return {
        "revision": "fixture",
        "research_only": False,
        "pit_verified": True,
        "tradability_verified": True,
        "survivorship_bias_resolved": True,
        "days": ["d"] * 720,
        "rolling": [{}] * 12,
        "benchmark": {"type": "total return, close to close"},
        "data": {
            "stock_market_tail": [],
            "batch_fields": [
                "id",
                "dataset",
                "source_name",
                "status",
                "row_count",
                "accepted_count",
            ],
            "batches": [[1, "daily_bar", "dump", "success", 10000, 9500]],
            "price_check": {"symbols": 200},
        },
        "config": {"rebalance_interval": 20},
        "policy": {
            "ic_horizon": 20,
            "min_ic_observations": 60,
            "allow_flip_min_training_days": None,
            "deduplication": "correlation_cluster_v1",
        },
        "as_stored": {
            "gate_exit": {
                "top20_base": {"trades": 100},
                "top20_status": {
                    "trades": 90,
                    "audit": {
                        "security_days": 10000,
                        "bands": {"missing_reference": 100},
                    },
                },
            }
        },
        "qualification_evidence": {
            "sensitivity_surface": True,
            "slippage_tiers": True,
            "cash_yield": True,
            "neutralization": True,
        },
    }


def by_gate(gate, artifact):
    return {check.gate: check for check in gate.evaluate(artifact)}


def test_qualified_fixture_passes_every_gate(gate):
    checks = gate.evaluate(qualified_artifact())
    assert len(checks) == 8
    assert all(check.ok for check in checks), [c.detail for c in checks if not c.ok]


@pytest.mark.skipif(not DEFAULT_ARTIFACT.exists(), reason="需要本地回测产物")
def test_current_training_ic_v1_artifact_is_rejected(gate):
    artifact = json.loads(DEFAULT_ARTIFACT.read_text(encoding="utf-8"))
    checks = by_gate(gate, artifact)
    assert len(checks) == 8
    assert not any(check.ok for check in checks.values())
    assert "pit_verified" in checks["G1"].detail
    assert "research_only" in checks["G2"].detail
    assert "240/720" in checks["G3"].detail
    assert "price" in checks["G4"].detail
    assert "0/239" in checks["G5"].detail
    assert "ic_horizon=1" in checks["G6"].detail
    assert "状态表未到回测末日" in checks["G7"].detail


@pytest.mark.parametrize(
    ("gate_id", "mutate"),
    [
        ("G1", lambda a: a.update(pit_verified=False)),
        ("G2", lambda a: a.update(research_only=True)),
        ("G3", lambda a: a.update(days=["d"] * 100)),
        ("G4", lambda a: a.update(benchmark={"type": "price, close to close"})),
        ("G5", lambda a: a["as_stored"]["gate_exit"]["top20_status"].update(trades=0)),
        ("G6", lambda a: a["policy"].update(ic_horizon=1)),
        ("G7", lambda a: a["data"].update(stock_market_tail=[["2026-12-25"]])),
        ("G8", lambda a: a["qualification_evidence"].update(cash_yield=False)),
    ],
)
def test_each_gate_blocks_on_its_own(gate, gate_id, mutate):
    artifact = qualified_artifact()
    mutate(artifact)
    checks = by_gate(gate, artifact)
    assert not checks[gate_id].ok
    assert sum(1 for check in checks.values() if not check.ok) == 1


def test_flip_and_weak_observations_and_dedup_block_g6(gate):
    artifact = qualified_artifact()
    artifact["policy"].update(
        allow_flip_min_training_days=60,
        min_ic_observations=10,
        deduplication="directed_five_day_return_v1",
    )
    detail = by_gate(gate, artifact)["G6"].detail
    assert "min_ic_observations=10" in detail
    assert "方向翻转仍开启" in detail
    assert "未覆盖相关性聚类" in detail


def test_missing_reference_rate_blocks_g5(gate):
    artifact = qualified_artifact()
    artifact["as_stored"]["gate_exit"]["top20_status"]["audit"]["bands"][
        "missing_reference"
    ] = 1000
    assert "10.0%" in by_gate(gate, artifact)["G5"].detail


def test_report_mode_is_json_and_never_fails_ci(gate, tmp_path, capsys):
    path = tmp_path / "artifact.json"
    path.write_text(json.dumps(qualified_artifact()), encoding="utf-8")
    assert gate.main(["--artifact", str(path), "--report"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["decision"] == "allow"
    assert payload["passed"] == payload["total"] == 8


def test_default_mode_is_fail_closed(gate, tmp_path, capsys):
    path = tmp_path / "artifact.json"
    path.write_text(json.dumps(qualified_artifact() | {"pit_verified": False}), encoding="utf-8")
    assert gate.main(["--artifact", str(path)]) == 1
    assert "禁止晋级" in capsys.readouterr().out


def test_missing_artifact_returns_distinct_error(gate, tmp_path):
    assert gate.main(["--artifact", str(tmp_path / "nope.json")]) == 2


def test_runner_exposes_the_step_for_ci():
    runner = runpy.run_path(str(GATE.parent / "ci_check.py"))
    commands = [command for _, command in runner["check_steps"]("backend")]
    assert [
        "uv",
        "run",
        "--extra",
        "dev",
        "python",
        "../scripts/research_qualification_gate.py",
        "--report",
    ] in commands
