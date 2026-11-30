#!/usr/bin/env bash
set -euo pipefail

benchmark_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd "$benchmark_dir/../.." && pwd)"
state_dir="$repo_dir/build/benchmark/kind-hold"
kubeconfig="$state_dir/kubeconfig"
cluster_name=open-rush-hold-bench
context_name="kind-$cluster_name"
kubectl_cmd=(kubectl --kubeconfig "$kubeconfig" --context "$context_name")

case "${1:-}" in
  up)
    mkdir -p "$state_dir"
    "$repo_dir/gradlew" -p "$repo_dir" bootJar
    image_dir="$(mktemp -d "$state_dir/image.XXXXXXXX")"
    trap 'rm -f "$image_dir/app.jar" "$image_dir/images.tar"; rmdir "$image_dir"' EXIT
    cp "$repo_dir/build/libs/open-rush-0.0.1-SNAPSHOT.jar" "$image_dir/app.jar"
    docker build --provenance=false -t open-rush:kind-hold -f "$benchmark_dir/Dockerfile" "$image_dir"

    if [[ ! -f "$kubeconfig" ]]; then
      image_option=()
      if [[ -n "${KIND_NODE_IMAGE:-}" ]]; then
        image_option=(--image "$KIND_NODE_IMAGE")
      fi
      kind create cluster --name "$cluster_name" --config "$benchmark_dir/cluster.yaml" \
        --kubeconfig "$kubeconfig" --wait 90s "${image_option[@]}"
    fi
    architecture="$(docker version --format '{{.Server.Arch}}')"
    docker image inspect postgres:18 >/dev/null 2>&1 || docker pull postgres:18
    docker image save --platform "linux/$architecture" --output "$image_dir/images.tar" open-rush:kind-hold postgres:18
    kind load image-archive --name "$cluster_name" "$image_dir/images.tar"
    existing_app="$("${kubectl_cmd[@]}" get deployment/open-rush --ignore-not-found -o name)"
    "${kubectl_cmd[@]}" apply -f "$benchmark_dir/workloads.yaml"
    if [[ -n "$existing_app" ]]; then
      "${kubectl_cmd[@]}" rollout restart deployment/open-rush
    fi
    "${kubectl_cmd[@]}" rollout status deployment/postgres --timeout=120s
    "${kubectl_cmd[@]}" rollout status deployment/open-rush --timeout=120s
    curl -fsS --retry 5 --retry-connrefused --max-time 3 http://127.0.0.1:18081/actuator/health
    ;;
  down)
    kind delete cluster --name "$cluster_name" --kubeconfig "$kubeconfig"
    rm -f "$kubeconfig"
    ;;
  *)
    echo "Usage: $0 up|down" >&2
    exit 2
    ;;
esac
