import json
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "benchmarks/analyze_pd_aiperf.py"
EPOCH_NS = 1_800_000_000_000_000_000


def record(start_ms, end_ms, *, e2e=None, ttft=None, tpot=None, phase="profiling"):
    # AIPerf writes wall-clock boundaries in ns and display metrics in ms.
    return {
        "metadata": {
            "request_start_ns": EPOCH_NS + start_ms * 1_000_000,
            "request_end_ns": EPOCH_NS + end_ms * 1_000_000,
            "benchmark_phase": phase,
            "was_cancelled": False,
        },
        "metrics": {
            name: {"value": value, "unit": "ms"}
            for name, value in (
                ("request_latency", e2e),
                ("time_to_first_token", ttft),
                ("inter_token_latency", tpot),
            )
            if value is not None
        },
    }


def run_cli(tmp_path, records, *args):
    path = tmp_path / "profile_export.jsonl"
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in records), encoding="utf-8"
    )
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(path), *args], capture_output=True, text=True
    )


def test_joint_slo_and_successful_e2e_over_the_client_window(tmp_path):
    failed = record(50, 1000, e2e=950, ttft=1, tpot=1)
    failed["error"] = {"type": "ServerError", "code": 503}
    cancelled = record(60, 2000)
    cancelled["metadata"]["was_cancelled"] = True
    rows = [
        record(-1000, -100, e2e=900, phase="warmup"),
        failed,
        record(0, 100, e2e=100, ttft=40, tpot=20),  # equality passes
        record(10, 210, e2e=200, ttft=80, tpot=10),  # TTFT miss
        record(20, 320, e2e=300, ttft=20, tpot=50),  # TPOT miss
        record(30, 430, e2e=400, ttft=40, tpot=20),  # E2E miss
        record(40, 140, e2e=100, ttft=100),  # no decode interval
        cancelled,
    ]

    result = run_cli(
        tmp_path, rows, "--ttft-ms", "40", "--tpot-ms", "20", "--e2e-ms", "300"
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert (
        report["profiling_requests"],
        report["successful_requests"],
        report["failed_requests"],
    ) == (7, 5, 2)
    assert report["e2e_ms"] == pytest.approx(
        {"n": 5, "p50": 200, "p95": 380, "p99": 396}
    )
    assert report["slo_ms"] == {"ttft": 40, "tpot": 20, "e2e": 300}
    assert report["slo_missing_requests"] == 1
    assert report["slo_met_requests"] == 1
    assert report["window_seconds"] == pytest.approx(2)
    assert report["goodput_req_s"] == pytest.approx(0.5)


def test_missing_metrics_affect_only_the_requested_slo(tmp_path):
    row = record(0, 1000, ttft=20)
    row["error"] = None
    result = run_cli(tmp_path, [row], "--ttft-ms", "25")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["e2e_ms"] == {"n": 0, "p50": None, "p95": None, "p99": None}
    assert report["successful_requests"] == report["slo_met_requests"] == 1
    assert report["slo_missing_requests"] == 0
    assert report["goodput_req_s"] == 1


def test_e2e_only_does_not_imply_an_slo(tmp_path):
    # AIPerf's request_latency ends at the last content response. An ending
    # usage-only chunk can extend the wall-clock window.
    result = run_cli(tmp_path, [record(0, 105, e2e=100)])
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["window_seconds"] == pytest.approx(0.105)
    assert report["e2e_ms"] == {"n": 1, "p50": 100, "p95": 100, "p99": 100}
    assert report["slo_met_requests"] is None and report["goodput_req_s"] is None


def test_failure_before_a_response_has_no_e2e_or_elapsed_rate(tmp_path):
    # An AIPerf preflight failure can have identical start and end timestamps.
    failed = record(0, 0)
    failed["error"] = {"code": 401, "type": "ClientResponseError"}
    result = run_cli(tmp_path, [failed], "--e2e-ms", "100")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["failed_requests"] == 1 and report["window_seconds"] == 0
    assert report["e2e_ms"]["n"] == 0 and report["e2e_ms"]["p95"] is None
    assert report["slo_met_requests"] == 0 and report["goodput_req_s"] is None


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [record(0, 100, phase="warmup")],
        [record(100, 0)],
        [{"request_latency": {"unit": "ms", "avg": 12}}],  # aggregate file
    ],
    ids=["empty", "warmup-only", "invalid-window", "aggregate-instead-of-records"],
)
def test_invalid_export_has_no_report(tmp_path, rows):
    result = run_cli(tmp_path, rows, "--e2e-ms", "500")
    assert result.returncode != 0
    assert result.stderr and not result.stdout.strip()
