#!/usr/bin/env bash
set -euo pipefail

deploy_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd "$deploy_dir/../.." && pwd)"
state_dir="$repo_dir/build/kind-dev"
cluster_name=open-rush-dev
kubeconfig="$state_dir/kubeconfig"
kubectl_cmd=(kubectl --kubeconfig "$kubeconfig" --context "kind-$cluster_name")
api_url=http://127.0.0.1:18082

case "${1:-}" in
  up)
    mkdir -p "$state_dir"
    "$repo_dir/docker/build-app-image.sh" open-rush:kind-dev

    if [[ ! -f "$kubeconfig" ]]; then
      image_option=()
      if [[ -n "${KIND_NODE_IMAGE:-}" ]]; then
        image_option=(--image "$KIND_NODE_IMAGE")
      fi
      kind create cluster --name "$cluster_name" --config "$deploy_dir/cluster.yaml" \
        --kubeconfig "$kubeconfig" --wait 90s "${image_option[@]}"
    fi

    dependencies=(postgres:18 redis:8.2.11-alpine mrpark219/demo-pg:0.1.0)
    architecture="$(docker version --format '{{.Server.Arch}}')"
    for image in "${dependencies[@]}"; do
      docker image inspect --platform "linux/$architecture" "$image" >/dev/null 2>&1 ||
        docker pull --platform "linux/$architecture" "$image"
    done

    archive_dir="$(mktemp -d "$state_dir/images.XXXXXXXX")"
    trap 'rm -f "$archive_dir/images.tar"; rmdir "$archive_dir"' EXIT
    docker image save --platform "linux/$architecture" --output "$archive_dir/images.tar" \
      open-rush:kind-dev "${dependencies[@]}"
    kind load image-archive --name "$cluster_name" "$archive_dir/images.tar"

    "${kubectl_cmd[@]}" apply -f "$deploy_dir/dependencies.yaml"
    for deployment in postgres redis demo-pg; do
      "${kubectl_cmd[@]}" rollout status "deployment/$deployment" --timeout=180s
    done

    existing_app="$("${kubectl_cmd[@]}" get deployment/open-rush --ignore-not-found -o name)"
    "${kubectl_cmd[@]}" apply -f "$deploy_dir/app.yaml"
    if [[ -n "$existing_app" ]]; then
      "${kubectl_cmd[@]}" rollout restart deployment/open-rush
    fi
    "${kubectl_cmd[@]}" rollout status deployment/open-rush --timeout=180s
    curl -fsS --retry 5 --retry-connrefused --max-time 3 "$api_url/actuator/health"
    printf '\nOpen Rush API: %s\n' "$api_url"
    "${kubectl_cmd[@]}" exec -i deployment/postgres -- \
      psql -X -q -v ON_ERROR_STOP=1 -U open_rush -d open_rush < "$deploy_dir/seed.sql"
    ;;
  down)
    if [[ -f "$kubeconfig" ]]; then
      kind delete cluster --name "$cluster_name" --kubeconfig "$kubeconfig"
      rm -f "$kubeconfig"
    fi
    ;;
  *)
    echo "Usage: $0 up|down" >&2
    exit 2
    ;;
esac
