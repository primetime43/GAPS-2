# Docker updater integration check

Pull requests run this check against a locally built GAPS image. The publishing workflows run it against the exact image they are about to push. To run it locally with a Linux Docker engine, use Bash from the repository root:

```sh
docker build -f docker/Dockerfile -t gaps-upgrade-candidate .
bash backend/tests/integration/check_docker_updates.sh gaps-upgrade-candidate
```

The check verifies that standard and release Compose files publish port 4277 for LAN access by default. It then replaces a legacy container that has a LAN port mapping and neither `GAPS_BIND_ADDRESS` nor `GAPS_HTTP_PASSWORD`. The replacement must preserve the published port and answer a request from another container addressed to the NAS hostname. The check also covers saved-selection recovery and rollback after a failed startup. It uses uniquely named test resources and the candidate image already on disk.
