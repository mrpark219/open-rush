#!/usr/bin/env python3
"""Measure the repeatable reservation hold throughput of the local kind deployment."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import subprocess
from threading import Event, Thread
from time import monotonic, sleep
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "build/benchmark/kind-hold"
BASE_URL = "http://127.0.0.1:18081"
KUBECTL = [
    "kubectl", "--kubeconfig", str(STATE / "kubeconfig"),
    "--context", "kind-open-rush-hold-bench",
]


def kubectl(*args, **kwargs):
    return subprocess.run([*KUBECTL, *args], text=True, check=True, timeout=15, **kwargs)


def postgres(*args, script=None):
    return kubectl(
        "exec", "-i", "deployment/postgres", "--", "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
        "-U", "benchmark", "-d", "open_rush_benchmark", *args, input=script, capture_output=True,
    ).stdout.strip()


def cpu_counters(deployment):
    raw = kubectl("exec", f"deployment/{deployment}", "--", "cat", "/sys/fs/cgroup/cpu.stat", capture_output=True)
    return {key: int(value) for key, value in (line.split() for line in raw.stdout.splitlines())}


def pool_metric(metric):
    with urlopen(f"{BASE_URL}/actuator/metrics/hikaricp.connections.{metric}", timeout=1) as response:
        return json.load(response)["measurements"][0]["value"]


def wait_for_idle():
    deadline = monotonic() + 60
    idle_samples = 0
    while monotonic() < deadline:
        try:
            idle = pool_metric("pending") == 0 and pool_metric("active") == 0
        except OSError:
            idle = False
        idle_samples = idle_samples + 1 if idle else 0
        if idle_samples == 3:
            return
        sleep(1)
    raise RuntimeError("Open Rush did not recover to an idle connection pool")


def metrics_sample(stop, path):
    with path.open("w") as output:
        start = monotonic()
        while not stop.is_set():
            try:
                pending = pool_metric("pending")
            except (OSError, ValueError, KeyError, IndexError):
                pending = None
            output.write(json.dumps({"elapsedSeconds": round(monotonic() - start, 2), "pendingConnections": pending}) + "\n")
            output.flush()
            stop.wait(2)


def run_round(output, label, rate, seconds, *, observe=True, smoke=False, idle_check=wait_for_idle,
              start_observation=None, stop_observation=None):
    requests = rate * seconds
    idle_check()
    postgres("-v", f"requests={requests}", script=(ROOT / "benchmarks/seed.sql").read_text())
    summary_path = output / f"{label}.json"
    samples_path = output / f"{label}-metrics.jsonl"
    results_path = output / f"{label}.log"
    command = [
        "k6", "run", "--quiet", "-e", f"BASE_URL={BASE_URL}", "-e", "CASE=queue-baseline",
        "-e", f"REQUESTS={requests}", "-e", f"VUS={max(32, min(2000, rate * 2))}",
        "-e", f"ARRIVAL_SECONDS={seconds}", "-e", f"HOLD_TIMEOUT_MS={5000 if smoke else 1000}",
        "-e", f"SUMMARY={summary_path}", str(ROOT / "benchmarks/queue.js"),
    ]
    deployments = ("open-rush", "postgres") if observe else ("postgres",) if start_observation else ()
    before = {deployment: cpu_counters(deployment) for deployment in deployments}
    stop_sampling = Event()
    sampler = Thread(target=metrics_sample, args=(stop_sampling, samples_path)) if observe else None
    if sampler:
        sampler.start()
    if start_observation:
        start_observation()
    try:
        with results_path.open("w") as log:
            elapsed_start = monotonic()
            process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=seconds + 50)
            elapsed = monotonic() - elapsed_start
    finally:
        if sampler:
            stop_sampling.set()
            sampler.join()
        if stop_observation:
            stop_observation()

    if not summary_path.exists():
        raise RuntimeError(f"k6 did not write a report: {results_path}")
    after = {deployment: cpu_counters(deployment) for deployment in deployments}
    metrics = json.loads(summary_path.read_text())["metrics"]
    def count(name):
        return metrics.get(name, {}).get("values", {}).get("count", 0)

    started = count("queue_arrivals")
    successful = count("queue_hold_successes")
    dropped = count("dropped_iterations")
    latency = metrics.get("queue_hold_ms", {}).get("values", {})
    if started != successful:
        idle_check()
    stored = int(postgres("-c", "SELECT count(*) FROM reservations"))
    verification = postgres("-v", "scenario=queue-baseline", "-v", f"requests={requests}",
                            script=(ROOT / "benchmarks/verify.sql").read_text())
    (output / f"{label}-db.txt").write_text(verification + "\n")
    if not successful <= stored <= started:
        raise RuntimeError(f"Unexpected HTTP/DB counts: HTTP {successful}, DB {stored}, started {started}")
    if process.returncode not in (0, 99):
        raise RuntimeError(f"k6 exited with code {process.returncode}: {results_path}")

    pending_samples = []
    if sampler:
        pending_samples = [sample["pendingConnections"] for sample in map(json.loads, samples_path.read_text().splitlines())
                           if sample["pendingConnections"] is not None]
    failure_rate = (started - successful) / started if started else 1
    result = {
        "label": label,
        "targetPerSecond": rate,
        "durationSeconds": seconds,
        "started": started,
        "succeeded": successful,
        "stored": stored,
        "failed": started - successful,
        "dropped": dropped,
        "failureRate": failure_rate,
        "successfulDuringArrivalTps": count("queue_successes_during_arrival") / seconds,
        "reservationP95Ms": latency.get("p(95)"),
        "reservationP99Ms": latency.get("p(99)"),
        "unexpected": count("queue_unexpected_responses"),
        "healthFailures": count("queue_health_failures"),
        "cpu": {
            deployment: {
                "averageCores": round((after[deployment]["usage_usec"] - before[deployment]["usage_usec"]) / (elapsed * 1e6), 3),
                "throttledPeriods": after[deployment]["nr_throttled"] - before[deployment]["nr_throttled"],
            }
            for deployment in deployments
        },
        "maxPendingConnections": max(pending_samples, default=None),
        "pendingConnectionSamples": len(pending_samples),
        "dbConsistency": True,
    }
    result["validLoad"] = started == requests and dropped == 0
    healthy = result["validLoad"] and process.returncode == 0 and result["healthFailures"] == 0
    within_limits = failure_rate <= 0.001 and latency.get("p(95)", float("inf")) < 500
    result["passed"] = healthy and (successful == requests if smoke else within_limits)
    print(json.dumps(result), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rates", nargs="+", type=int, default=[50, 100, 200, 300],
                        help="ascending initial rates in requests per second")
    parser.add_argument("--max-rate", type=int, default=1200, help="upper bound for the search")
    parser.add_argument("--resolution", type=int, default=25, help="maximum gap between adjacent test points")
    paths = parser.add_mutually_exclusive_group()
    paths.add_argument("--output", type=Path, default=STATE / datetime.now().strftime("%Y%m%d-%H%M%S"))
    paths.add_argument("--resume", type=Path, help="reuse completed measurements in an existing results directory")
    parser.add_argument("--smoke-only", action="store_true")
    args = parser.parse_args()
    if args.rates != sorted(set(args.rates)) or not 0 < args.rates[0] <= args.rates[-1] <= args.max_rate or args.resolution < 1:
        parser.error("rates must ascend, with positive rates, resolution and search limit")
    output = (args.resume or args.output).resolve()
    summary = {"runs": [], "lastPassingRate": None, "firstFailingRate": None, "verifiedRate": None}
    summary_path = output / "results.json"
    if args.resume:
        summary = json.loads(summary_path.read_text())
    else:
        output.mkdir(parents=True, exist_ok=False)
        for name, resources in (("nodes", "nodes"), ("workloads", "deploy,svc,pods")):
            with (output / f"{name}.txt").open("w") as log:
                kubectl("get", resources, "-o", "wide", stdout=log)
    completed = {run.get("test", run["label"]): run for run in summary["runs"]}
    print(f"Results: {output}", flush=True)

    def measure(label, rate, seconds, *, observe=True):
        existing = completed.get(label)
        if (existing and existing["validLoad"] and not label.endswith("-warmup")
                and (existing["passed"] or label != "smoke")):
            return existing["passed"]
        run_label = label
        attempt = 1
        while (output / f"{run_label}.log").exists():
            attempt += 1
            run_label = f"{label}-retry-{attempt}"
        result = run_round(output, run_label, rate, seconds, observe=observe, smoke=label == "smoke")
        result["test"] = label
        summary["runs"].append(result)
        summary_path.write_text(json.dumps(summary, indent=2) + "\n")
        if not result["validLoad"]:
            raise RuntimeError(f"Invalid load: inspect k6 resources and {output / (run_label + '.log')}")
        return result["passed"]

    if not measure("smoke", 2, 5, observe=False):
        raise RuntimeError("The 10-request deployment check failed")
    if args.smoke_only:
        return

    def benchmark(label, rate, seconds):
        if label in completed and completed[label]["validLoad"]:
            return completed[label]["passed"]
        if not measure(f"{label}-warmup", 25, 30, observe=False):
            raise RuntimeError(f"Warmup failed before {label}")
        return measure(label, rate, seconds)

    lower, upper = 0, None
    for rate in args.rates:
        if benchmark(f"scan-{rate}", rate, 60):
            lower = rate
        else:
            upper = rate
            break
    while upper is None and lower < args.max_rate:
        rate = min(args.max_rate, lower + 100)
        if benchmark(f"scan-{rate}", rate, 60):
            lower = rate
        else:
            upper = rate
    while upper is not None and upper - lower > args.resolution:
        rate = (lower + upper) // 2
        if benchmark(f"scan-{rate}", rate, 60):
            lower = rate
        else:
            upper = rate

    summary.update(lastPassingRate=lower or None, firstFailingRate=upper)
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")
    if not lower:
        raise RuntimeError("No passing exploration point")

    for rate in range(lower, 0, -args.resolution):
        if all(benchmark(f"verify-{rate}-{repeat}", rate, 180) for repeat in range(1, 4)):
            summary["verifiedRate"] = rate
            break
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")
    print(f"Exploration boundary: {lower} to {upper}. Repeated 3-minute passing rate: {summary['verifiedRate']}.", flush=True)
    if summary["verifiedRate"] is None:
        raise RuntimeError("No tested rate passed repeated verification")


if __name__ == "__main__":
    main()
