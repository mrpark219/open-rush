#!/usr/bin/env python3
"""Compare fixed replica counts and CPU-based autoscaling on the hold benchmark."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
from threading import Event, Thread
from time import monotonic, sleep, time
from urllib.parse import urlencode

from measure import STATE, kubectl, run_round

MODES = ("fixed-1", "fixed-2", "hpa")
HPA_MANIFEST = Path(__file__).with_name("hpa.yaml")


def get(*args, **kwargs):
    return json.loads(kubectl("get", *args, capture_output=True, **kwargs).stdout)


def pod_list():
    return get("pods", "-l", "app=open-rush", "-o", "json")["items"]


def ready_at(pod):
    return next(
        (condition["lastTransitionTime"] for condition in pod["status"].get("conditions", [])
         if condition["type"] == "Ready" and condition["status"] == "True"),
        None,
    )


def pod_metric(name, metric, *tags, statistic="VALUE"):
    query = "?" + urlencode([("tag", tag) for tag in tags]) if tags else ""
    path = f"/api/v1/namespaces/default/pods/{name}:18080/proxy/actuator/metrics/{metric}{query}"
    try:
        values = get("--raw", path)["measurements"]
        return next(value["value"] for value in values if value["statistic"] == statistic)
    except CalledProcessError as error:
        if statistic == "COUNT" and "NotFound" in error.stderr:
            return 0
        raise


def wait_for_idle():
    deadline = monotonic() + 60
    consecutive = 0
    while monotonic() < deadline:
        ready = [pod["metadata"]["name"] for pod in pod_list() if ready_at(pod)]
        try:
            idle = ready and all(pod_metric(name, f"hikaricp.connections.{metric}") == 0
                                 for name in ready for metric in ("active", "pending"))
        except (CalledProcessError, TimeoutExpired):
            idle = False
        consecutive = consecutive + 1 if idle else 0
        if consecutive == 3:
            return
        sleep(1)
    raise RuntimeError("The benchmark connection pools did not become idle")


def pod_sample(pod):
    metadata = pod["metadata"]
    name = metadata["name"]
    ready = ready_at(pod)
    sample = {"name": name, "createdAt": metadata["creationTimestamp"], "readyAt": ready}
    if ready and not metadata.get("deletionTimestamp"):
        try:
            sample["pending"] = pod_metric(name, "hikaricp.connections.pending")
            sample["connections"] = pod_metric(name, "hikaricp.connections")
            sample["completed201"] = pod_metric(
                name, "http.server.requests", "method:POST", "uri:/reservations", "status:201", statistic="COUNT",
            )
        except (CalledProcessError, TimeoutExpired) as error:
            sample["metricError"] = str(error)
    return sample


def sample_hpa(stop, path):
    with path.open("w") as output, ThreadPoolExecutor(max_workers=2) as pool:
        while not stop.is_set():
            sample = {"atMs": int(time() * 1000)}
            try:
                hpa = kubectl("get", "hpa/open-rush", "--ignore-not-found", "-o", "json", capture_output=True).stdout
                if hpa:
                    sample["hpa"] = json.loads(hpa).get("status", {})
                pods = pod_list()
                sample["pods"] = list(pool.map(pod_sample, pods))
                usage = get("--raw", "/apis/metrics.k8s.io/v1beta1/namespaces/default/pods")["items"]
                sample["cpuUsage"] = {
                    pod["metadata"]["name"]: pod["containers"][0]["usage"]["cpu"]
                    for pod in usage if pod["containers"][0]["name"] in ("open-rush", "postgres")
                }
            except (CalledProcessError, TimeoutExpired) as error:
                sample["error"] = str(error)
            output.write(json.dumps(sample) + "\n")
            output.flush()
            stop.wait(5)


def elapsed_seconds(timestamp, arrival_ms):
    if timestamp is None:
        return None
    timestamp_ms = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp() * 1000
    return round((timestamp_ms - arrival_ms) / 1000, 2)


def summarize_timeline(path, initial_pods, arrival_ms):
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    samples = [entry for entry in entries if "pods" in entry]
    after_start = [entry for entry in entries if arrival_ms is not None and entry["atMs"] >= arrival_ms]
    decision = next((entry for entry in after_start if entry.get("hpa", {}).get("desiredReplicas", 0) > 1), None)
    new_pods = [(entry, pod) for entry in after_start for pod in entry.get("pods", [])
                if pod["name"] not in initial_pods]
    ready = next((pod["readyAt"] for _, pod in new_pods if pod.get("readyAt")), None)
    serving = next((entry["atMs"] for entry, pod in new_pods if pod.get("completed201", 0) > 0), None)
    scaled = decision["hpa"].get("lastScaleTime") if decision else None
    ready_samples = ([pod for pod in entry.get("pods", []) if pod["readyAt"]] for entry in after_start)
    pool_samples = [pods for pods in ready_samples if pods
                    and all("pending" in pod and "connections" in pod for pod in pods)]
    pod_totals = {}
    for entry in samples:
        for pod in entry.get("pods", []):
            if "completed201" in pod:
                pod_totals.setdefault(pod["name"], []).append(pod["completed201"])
    hpa_utilizations = [
        metric["resource"]["current"]["averageUtilization"]
        for entry in after_start
        for metric in entry.get("hpa", {}).get("currentMetrics", [])
        if metric["type"] == "Resource" and "averageUtilization" in metric["resource"]["current"]
    ]
    return {
        "initialPods": sorted(initial_pods),
        "maxReadyPods": max((sum(bool(pod["readyAt"]) for pod in entry["pods"]) for entry in samples), default=0),
        "scaleDecisionSeconds": round((decision["atMs"] - arrival_ms) / 1000, 2) if decision else None,
        "scaleAppliedSeconds": elapsed_seconds(scaled, arrival_ms),
        "secondReadySeconds": elapsed_seconds(ready, arrival_ms),
        "secondServingObservedSeconds": round((serving - arrival_ms) / 1000, 2) if serving is not None else None,
        "maxHpaCpuUtilizationPercent": max(hpa_utilizations, default=None),
        "maxPendingConnections": max((sum(pod["pending"] for pod in pods) for pods in pool_samples), default=None),
        "pendingConnectionSamples": len(pool_samples),
        "maxPoolConnections": max((sum(pod["connections"] for pod in pods) for pods in pool_samples), default=None),
        "observed201ByPod": {
            name: counts[-1] - (counts[0] if name in initial_pods else 0)
            for name, counts in pod_totals.items()
        },
        "samples": len(samples),
    }


def configure(mode):
    kubectl("delete", "hpa/open-rush", "--ignore-not-found")
    replicas = 2 if mode == "fixed-2" else 1
    kubectl("scale", "deployment/open-rush", f"--replicas={replicas}")
    deadline = monotonic() + 120
    while monotonic() < deadline:
        pods = pod_list()
        if len(pods) == replicas and all(ready_at(pod) and not pod["metadata"].get("deletionTimestamp") for pod in pods):
            return
        sleep(2)
    raise RuntimeError(f"{mode} did not reach {replicas} Ready replicas")


def measure(output, mode, rate, seconds, repetition, warmup_seconds):
    configure(mode)
    label = f"{mode}-{rate}-{repetition}"
    warmup = run_round(output, f"{label}-warmup", 25, warmup_seconds, observe=False, smoke=True, idle_check=wait_for_idle)
    if not warmup["passed"]:
        warmup = run_round(output, f"{label}-warmup-retry", 25, warmup_seconds, observe=False,
                           smoke=True, idle_check=wait_for_idle)
        if not warmup["passed"]:
            raise RuntimeError(f"Warmup failed before {label}")
    initial_pods = {pod["metadata"]["name"] for pod in pod_list()}
    timeline = output / f"{label}-timeline.jsonl"
    stop = Event()
    sampler = Thread(target=sample_hpa, args=(stop, timeline))

    def start():
        if mode == "hpa":
            kubectl("apply", "-f", str(HPA_MANIFEST))
        sampler.start()

    def finish():
        stop.set()
        sampler.join()

    result = run_round(output, label, rate, seconds, observe=False, idle_check=wait_for_idle,
                       start_observation=start, stop_observation=finish)
    k6 = json.loads((output / f"{label}.json").read_text())["metrics"]
    arrival_ms = k6["queue_arrival_started_at_ms"]["values"]["value"]
    result.update(summarize_timeline(timeline, initial_pods, arrival_ms), mode=mode)
    if result["samples"] == 0:
        raise RuntimeError(f"No Pod samples collected in {timeline}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rates", nargs="+", type=int, default=[250, 375, 400])
    parser.add_argument("--modes", nargs="+", choices=MODES, default=list(MODES))
    parser.add_argument("--seconds", type=int, default=180)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--warmup-seconds", type=int, default=30)
    parser.add_argument("--output", type=Path, default=STATE / f"hpa-{datetime.now():%Y%m%d-%H%M%S}")
    args = parser.parse_args()
    if min(*args.rates, args.seconds, args.repeats, args.warmup_seconds) < 1:
        parser.error("rates, durations and repetitions must be positive")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    print(f"Results: {output}", flush=True)
    get("--raw", "/apis/metrics.k8s.io/v1beta1/namespaces/default/pods")
    for name, resources in (("nodes", "nodes"), ("workloads", "deploy,svc,pods")):
        (output / f"{name}.txt").write_text(kubectl("get", resources, "-o", "wide", capture_output=True).stdout)
    runs = []
    try:
        for rate in args.rates:
            for repetition in range(1, args.repeats + 1):
                for mode in args.modes:
                    result = measure(output, mode, rate, args.seconds, repetition, args.warmup_seconds)
                    runs.append(result)
                    (output / "results.json").write_text(json.dumps(runs, indent=2) + "\n")
                    print(json.dumps(result), flush=True)
    finally:
        kubectl("delete", "hpa/open-rush", "--ignore-not-found")
        kubectl("scale", "deployment/open-rush", "--replicas=1")


if __name__ == "__main__":
    main()
