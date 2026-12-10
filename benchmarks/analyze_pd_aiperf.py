"""Summarize client E2E latency and joint request SLOs from one AIPerf records export."""

import argparse
import json
import math
from pathlib import Path


# AIPerf 0.13 exports these as per-request scalar display values in milliseconds.
METRICS = {
    "e2e": "request_latency",
    "ttft": "time_to_first_token",
    "tpot": "inter_token_latency",
}


def metric_ms(metrics: dict, name: str) -> float | None:
    sample = metrics.get(name)
    if sample is None:
        return None
    if not isinstance(sample, dict) or sample.get("unit") != "ms":
        raise ValueError(f"{name} must be an AIPerf metric in ms")
    value = sample["value"]
    if value is None:  # AIPerf writes unavailable, non-finite observations as null.
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must have a finite nonnegative numeric value")
    return value


def profiling_requests(path: Path):
    """Read profiling rows, preserving error/cancellation timestamps for the rate window."""
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                meta = row["metadata"]
                if meta["benchmark_phase"] == "warmup":
                    continue
                if meta["benchmark_phase"] != "profiling":
                    raise ValueError(
                        f"unexpected benchmark_phase {meta['benchmark_phase']!r}"
                    )
                start, end = meta["request_start_ns"], meta["request_end_ns"]
                if (
                    type(start) is not int
                    or type(end) is not int
                    or not 0 <= start <= end
                ):
                    raise ValueError(
                        "expected ordered integer request_start_ns and request_end_ns"
                    )
                cancelled = meta.get("was_cancelled", False)
                if not isinstance(cancelled, bool):
                    raise ValueError("was_cancelled must be a boolean")
                if row.get("error") is not None or cancelled:
                    timings = None
                else:
                    metrics = row["metrics"]
                    if not isinstance(metrics, dict):
                        raise ValueError("expected a metrics object")
                    timings = {
                        key: metric_ms(metrics, name) for key, name in METRICS.items()
                    }
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{path}:{number}: {exc}") from exc
            yield start, end, timings


def percentile(sorted_values: list[float], quantile: float) -> float | None:
    if not sorted_values:
        return None
    # Linear interpolation between adjacent observations (NumPy's default).
    position = (len(sorted_values) - 1) * quantile
    index = int(position)
    lower = sorted_values[index]
    upper = sorted_values[math.ceil(position)]
    return lower + (upper - lower) * (position - index)


def summarize(path: Path, slo_ms: dict[str, float]) -> dict:
    """Count simultaneous threshold hits, using the elapsed wall time including drain."""
    first_start = last_end = None
    total = successful = missing = met = 0
    e2e_samples = []
    for start, end, timings in profiling_requests(path):
        first_start = start if first_start is None else min(first_start, start)
        last_end = end if last_end is None else max(last_end, end)
        total += 1
        if timings is None:
            continue
        successful += 1
        if timings["e2e"] is not None:
            e2e_samples.append(timings["e2e"])
        if slo_ms:
            if any(timings[key] is None for key in slo_ms):
                missing += 1
            elif all(timings[key] <= limit for key, limit in slo_ms.items()):
                met += 1

    if not total:
        raise ValueError(f"{path}: no profiling requests")
    seconds = (last_end - first_start) / 1_000_000_000
    e2e_samples.sort()
    return {
        "profiling_requests": total,
        "successful_requests": successful,
        "failed_requests": total - successful,
        "window_seconds": seconds,
        "e2e_ms": {
            "n": len(e2e_samples),
            **{f"p{p}": percentile(e2e_samples, p / 100) for p in (50, 95, 99)},
        },
        "slo_ms": slo_ms,
        "slo_missing_requests": missing if slo_ms else None,
        "slo_met_requests": met if slo_ms else None,
        "goodput_req_s": met / seconds if slo_ms and seconds > 0 else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "records", type=Path, help="profile_export.jsonl from one AIPerf run"
    )
    for key, name in METRICS.items():
        parser.add_argument(
            f"--{key}-ms",
            type=float,
            metavar="MS",
            help=f"inclusive {name} threshold in ms",
        )
    args = parser.parse_args()
    slo = {k: v for k in METRICS if (v := getattr(args, f"{k}_ms")) is not None}
    if any(not math.isfinite(v) or v < 0 for v in slo.values()):
        parser.error("SLO thresholds must be finite and nonnegative")
    try:
        result = summarize(args.records, slo)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
