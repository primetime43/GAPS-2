#!/usr/bin/env bash
set -euo pipefail

candidate=$(docker image inspect --format '{{.Id}}' "$1")
scratch=$(mktemp -d)
prefix="gaps-updater-test-$(basename "$scratch" | tr '[:upper:]' '[:lower:]')"
cleanup() {
  docker rm -f "$prefix-helper" "$prefix-app" >/dev/null 2>&1 || true
  docker network rm "$prefix-net" >/dev/null 2>&1 || true
  docker volume rm "$prefix-data" >/dev/null 2>&1 || true
  docker image rm "$prefix-old" "$prefix-broken" >/dev/null 2>&1 || true
  rm -f -- "$scratch/compose.yml"
  rmdir -- "$scratch"
}
trap cleanup EXIT

unset GAPS_BIND_ADDRESS GAPS_PORT GAPS_HTTP_PASSWORD
python3 .github/scripts/prepare_release.py --image-version develop --output-dir "$scratch"
for compose_file in docker/docker-compose.yml "$scratch/compose.yml"; do
  docker compose --env-file /dev/null -f "$compose_file" config --format json | python3 -c '
import json
import sys

service = json.load(sys.stdin)["services"]["gaps2"]
ports = service["ports"]
assert any(p["target"] == 4277 and p["published"] == "4277"
           and p.get("host_ip", "0.0.0.0") == "0.0.0.0" for p in ports), (sys.argv[1], ports)
assert not service["environment"].get("GAPS_HTTP_PASSWORD"), sys.argv[1]
' "$compose_file"
done

docker build -t "$prefix-old" --build-arg BUILD_NAME=old backend/tests/integration
docker build -t "$prefix-broken" --build-arg BUILD_NAME=broken --build-arg FAIL_START=1 backend/tests/integration
docker run --rm -v "$prefix-data:/app/data" "$candidate" python -c \
  'from app.services import config_store; config_store.put("preferences", {"language": "fr"})'
docker run --rm --name "$prefix-helper" \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$prefix-data:/managed-data" \
  -v "$PWD/backend:/work:ro" \
  -e PYTHONPATH=/work -e GAPS_TEST_PREFIX="$prefix" -e GAPS_TEST_CANDIDATE="$candidate" \
  "$prefix-old" python /work/tests/integration/check_docker_updates.py
