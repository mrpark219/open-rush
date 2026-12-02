#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <image-tag>" >&2
  exit 2
fi

docker_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd "$docker_dir/.." && pwd)"
"$repo_dir/gradlew" -p "$repo_dir" bootJar
image_dir="$(mktemp -d "$repo_dir/build/app-image.XXXXXXXX")"
trap 'rm -f "$image_dir/app.jar"; rmdir "$image_dir"' EXIT
cp "$repo_dir/build/libs/open-rush-0.0.1-SNAPSHOT.jar" "$image_dir/app.jar"
docker build --provenance=false -t "$1" -f "$docker_dir/Dockerfile" "$image_dir"
