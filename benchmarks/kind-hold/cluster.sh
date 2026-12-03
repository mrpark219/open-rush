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
    "$repo_dir/docker/build-app-image.sh" open-rush:kind-hold
    image_dir="$(mktemp -d "$state_dir/image.XXXXXXXX")"
    trap 'rm -f "$image_dir/images.tar"; rmdir "$image_dir"' EXIT

    if [[ ! -f "$kubeconfig" ]]; then
      image_option=()
      if [[ -n "${KIND_NODE_IMAGE:-}" ]]; then
        image_option=(--image "$KIND_NODE_IMAGE")
      fi
      kind create cluster --name "$cluster_name" --config "$benchmark_dir/cluster.yaml" \
        --kubeconfig "$kubeconfig" --wait 90s ${image_option[@]+"${image_option[@]}"}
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
  hpa)
    "${kubectl_cmd[@]}" set resources deployment/postgres --containers=postgres --requests=cpu=300m
    "${kubectl_cmd[@]}" set resources deployment/open-rush --containers=open-rush --requests=cpu=300m
    "${kubectl_cmd[@]}" rollout status deployment/postgres --timeout=120s
    "${kubectl_cmd[@]}" rollout status deployment/open-rush --timeout=120s
    metrics_version=v0.8.1
    metrics_image="registry.k8s.io/metrics-server/metrics-server:$metrics_version"
    image_dir="$(mktemp -d "$state_dir/metrics.XXXXXXXX")"
    trap 'rm -f "$image_dir/images.tar"; rmdir "$image_dir"' EXIT
    architecture="$(docker version --format '{{.Server.Arch}}')"
    docker image inspect "$metrics_image" >/dev/null 2>&1 || docker pull "$metrics_image"
    docker image save --platform "linux/$architecture" --output "$image_dir/images.tar" "$metrics_image"
    kind load image-archive --name "$cluster_name" "$image_dir/images.tar"
    curl -fsSL --max-time 30 \
      "https://github.com/kubernetes-sigs/metrics-server/releases/download/$metrics_version/components.yaml" |
      sed '/--kubelet-use-node-status-port/a\
        - --kubelet-insecure-tls
' | "${kubectl_cmd[@]}" apply -f -
    "${kubectl_cmd[@]}" -n kube-system rollout status deployment/metrics-server --timeout=120s
    "${kubectl_cmd[@]}" wait apiservice/v1beta1.metrics.k8s.io --for=condition=Available --timeout=60s
    ;;
  *)
    echo "Usage: $0 up|hpa|down" >&2
    exit 2
    ;;
esac
