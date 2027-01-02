# In-app release switching

**Settings > Updates** offers Stable, Develop, and Specific version. About shows the running version, channel, commit, and whether this is a Docker image built by GitHub Actions or a source checkout. With the updater connected it also shows the image repository: Docker Hub or GitHub Container Registry. These registries carry the same builds; GitHub Actions is the build system, not a separate installation type. Release history remains on About.

In-app switching requires the optional updater and an image containing this feature. Existing single-container installations keep working without it, but must update manually.

For SSH, use the [Synology setup commands](#synology-setup-over-ssh) once, then the [release switching commands](#switch-builds-over-ssh). If your updater is already connected, skip setup.

## Set up the updater

For a new installation, from the repository root:

```bash
docker compose -f docker/docker-compose.updates.yml up -d
```

This setup uses GitHub Container Registry, port 4277 on localhost, and the named data volume `gaps2-data`. To use Docker Hub, set `GAPS_IMAGE_REPOSITORY=primetime43/gaps-2` in your shell or Compose `.env` file before starting. Set `GAPS_INITIAL_TAG=develop` to bootstrap a development build. To allow LAN access, set `GAPS_BIND_ADDRESS=0.0.0.0`.

## Migrate an existing installation

Stop and remove the old GAPS container without deleting its data volume. Set `GAPS_DATA_VOLUME` to that existing named volume before starting the updater setup. For the original Compose file, the name will usually include the Compose project prefix; inspect the old container's `/app/data` mount to find it. If using a bind mount, change both `gaps2-data:/app/data` and `gaps2-data:/managed-data` to the same host directory. Carry over custom environment variables, including `GAPS2_CONFIG_KEY` if used, ports, and network settings. Do not run two GAPS instances against the same data volume.

The updater alone mounts the Docker socket; the app does not. Docker socket access grants control of the Docker host, so enable this only on a trusted installation. Keep GAPS behind an authenticated proxy if exposing it beyond your trusted network. The helper only accepts the configured, opted-in GAPS container and the two official image repositories.

### Synology setup over SSH

This example migrates a standalone container named `primetime43-gaps-2-1`, using `/volume1/docker/appdata/gaps-2` for data and port `4277`. It creates the app and updater directly, without a repository checkout or Compose file. Use either this setup or Compose, not both.

Change the first five values to match your container. Back up your data folder first, and add any custom environment variables (especially `GAPS2_CONFIG_KEY`), mounts, or network options to the app's `docker run` command. The example publishes port 4277 to your LAN and uses Develop to start with a build that includes the updater.

Paste the entire block into your NAS SSH terminal:

```bash
(
set -e
GAPS_CONTAINER=primetime43-gaps-2-1
GAPS_DATA=/volume1/docker/appdata/gaps-2
GAPS_PORT=4277
GAPS_UID=1000
GAPS_GID=1000

# Check the existing installation and download before stopping anything.
sudo test -d "$GAPS_DATA"
sudo docker inspect "$GAPS_CONTAINER" >/dev/null
if sudo docker inspect gaps2-updater >/dev/null 2>&1; then
  printf 'An updater already exists. Use the switching commands below.\n'
  exit 1
fi
sudo docker pull primetime43/gaps-2:develop

# Keep the old container as a stopped backup.
sudo docker stop "$GAPS_CONTAINER"
sudo docker update --restart=no "$GAPS_CONTAINER"
sudo docker rename "$GAPS_CONTAINER" "${GAPS_CONTAINER}-backup-$(date +%Y%m%d-%H%M%S)"

sudo docker run -d \
  --name "$GAPS_CONTAINER" \
  --restart unless-stopped \
  --label io.gaps.updates.enabled=true \
  -p "$GAPS_PORT:4277" \
  -e PUID="$GAPS_UID" -e PGID="$GAPS_GID" \
  -e GAPS_UPDATES_DIR=/control \
  --mount "type=bind,src=$GAPS_DATA,dst=/app/data" \
  -v gaps2-updates-control:/control \
  primetime43/gaps-2:develop

sudo docker run -d \
  --name gaps2-updater \
  --hostname gaps2-updater \
  --restart unless-stopped \
  --entrypoint python \
  -e GAPS_TARGET_CONTAINER="$GAPS_CONTAINER" \
  -e GAPS_IMAGE_REPOSITORY=primetime43/gaps-2 \
  -e PUID="$GAPS_UID" -e PGID="$GAPS_GID" \
  -v /var/run/docker.sock:/var/run/docker.sock \
  --mount "type=bind,src=$GAPS_DATA,dst=/managed-data" \
  -v gaps2-updates-control:/control \
  -v gaps2-updates-state:/state \
  primetime43/gaps-2:develop /app/docker_updater.py
)
```

Open `http://YOUR-NAS-IP:4277/settings/updates` and wait for the updater to connect. Leave the backup container stopped; it shares the same data folder. If setup stops with an error, check `sudo docker ps -a` before retrying. These commands are for one-time migration, not each release switch.

### Restore a missing Synology updater

If a failed `docker run` left `gaps2-updater` missing, the app and its saved data can still be intact. For the standalone setup above, this block recreates only the updater and reuses its existing volumes. It refuses to replace an existing container. Adjust the app name and data folder if yours differ.

The short lines build one command without backslash continuations. Paste the entire block:

```bash
(
set -e
GAPS_DATA=/volume1/docker/appdata/gaps-2
sudo test -d "$GAPS_DATA"
sudo docker inspect primetime43-gaps-2-1 >/dev/null
sudo docker volume inspect gaps2-updates-control >/dev/null
sudo docker volume inspect gaps2-updates-state >/dev/null
set -- docker run -d --name gaps2-updater
set -- "$@" --hostname gaps2-updater --restart unless-stopped
set -- "$@" --entrypoint python
set -- "$@" -e GAPS_TARGET_CONTAINER=primetime43-gaps-2-1
set -- "$@" -e GAPS_IMAGE_REPOSITORY=primetime43/gaps-2
set -- "$@" -e PUID=1000 -e PGID=1000
set -- "$@" -v /var/run/docker.sock:/var/run/docker.sock
set -- "$@" --mount "type=bind,src=$GAPS_DATA,dst=/managed-data"
set -- "$@" -v gaps2-updates-control:/control
set -- "$@" -v gaps2-updates-state:/state
sudo "$@" primetime43/gaps-2:develop /app/docker_updater.py
)
```

Then retry **Get latest Develop** under **Settings > Updates**. A previous error can remain displayed until the next update request succeeds.

Older updater builds use their hostname as a Docker container ID or name. Synology can retain an old hostname when recreating a container, causing a misleading shared-data-volume error even when both mounts match. The fixed hostname above works around that behavior. Current source identifies the running helper by its configured hostname, tolerates delayed container visibility during startup, and reports identification failures separately from mount mismatches.

## Switch builds

1. Open **Settings > Updates** and choose a channel or release version.
2. Click **Apply and restart**. Active scans stop during the restart.
3. The updater pulls the image, stops GAPS, backs up settings and saved scans, and starts the replacement with the existing ports, volumes, and network settings.
4. The page reconnects and reloads after the startup check passes. A failed startup restores the previous image and settings automatically.

On Synology, container removal can finish before the published port is released. Docker may also report one wildcard publication as separate IPv4 and IPv6 runtime bindings. The updater preserves the original publication, collapses that duplicate runtime expansion, briefly retries delayed port release, and removes an incomplete replacement before attempting rollback.

A persistent port-allocation failure can also come from overlapping bindings, even when no other container or host process owns the port. Older updaters copied Docker's expanded runtime port list into replacement and rollback specifications. An unspecified host address plus an explicit `::` binding for the same host port can then conflict. Current source preserves configured bindings, retains dynamically allocated host ports, and removes that overlap when creating replacements, including specifications saved in an older rollback journal. Refresh the separate updater container to install this fix; updating the app alone does not refresh the updater.

Updates are applied on demand, not automatically whenever a new build appears. The chosen image is saved by immutable image ID. If Compose recreates the original bootstrap image later, the updater reapplies that saved image. To intentionally go back to Stable, use the selector before changing the deployment externally.

The update result describes the **last completed request**, not whether you are current now. The helper heartbeat only indicates that the updater is connected. The Updates page separately compares the running commit with the Develop branch on GitHub and shows when GitHub was checked. A new commit may still be building; **Get latest Develop** installs the image published in your configured registry. If the commits differ, wait for the linked Docker workflow to finish and check again. GitHub lookup failures are shown as unknown, never as up to date.

New helpers also verify that the running container uses the selected image before reporting success and record a completion timestamp. The app rewords historical success messages from older helpers as well. Updating the app does not replace the separate updater container; recreate that helper with a current image to receive helper changes.

## Switch builds over SSH

With the updater connected, run **one** of these commands on the NAS. They use the same update process as the app, including backups and rollback. Change `4277` if you use a different host port. Each request restarts GAPS and stops active scans.

**Stable:**

```bash
curl -sS http://127.0.0.1:4277/api/updates/apply \
  -H 'Content-Type: application/json' -H 'X-GAPS-Update: 1' \
  -d '{"channel":"stable"}'
```

**Develop** (also pulls the newest Develop build when already on Develop):

```bash
curl -sS http://127.0.0.1:4277/api/updates/apply \
  -H 'Content-Type: application/json' -H 'X-GAPS-Update: 1' \
  -d '{"channel":"develop"}'
```

**Specific version** (enter a published release number when prompted):

```bash
printf 'Release version: '
read -r GAPS_VERSION
curl -sS http://127.0.0.1:4277/api/updates/apply \
  -H 'Content-Type: application/json' -H 'X-GAPS-Update: 1' \
  -d "{\"channel\":\"version\",\"version\":\"$GAPS_VERSION\"}"
```

A response saying `Update queued` means the request was accepted. Wait for GAPS to restart, then check the result:

```bash
curl -sS http://127.0.0.1:4277/api/updates
```

The response includes the running `build` and the `updater` state and message. A connection error during the restart is normal; check again after a few seconds. If the updater is unavailable, finish the one-time setup above. Stable and specific-version switches require a destination image supporting the updater; older images are rejected and the current build stays running.

## Version compatibility

Specific versions must be complete release numbers, such as `2.11.0`, and must support this updater protocol. Older releases are rejected before stopping the app because they would remove the controls needed to switch back; install those manually. A startup check cannot guarantee that every older release understands data written by a newer release.

## Backups and rollback

The updater retains the last three backups in its private `updates-state` volume. Each backup covers five files when present — `config.enc`, `.config.key`, `last_scan.json`, `last_tv_scan.json` and `scan_history.json`. SQLite databases, Audio profiles and per-profile results are outside this backup. For a full restore point, stop GAPS and back up the entire persistent data directory before upgrading. Keep any externally supplied encryption key with your recovery materials.

### First upgrade from JSON to SQLite

The first startup can take longer while GAPS imports existing data. Leave the data directory intact. GAPS keeps the original Audio profiles, scan results and per-server history JSON during the startup check. The encrypted `exclusions.pending` file lets GAPS recognize its own unfinished migration if the updater restores the old configuration.

If the startup check fails, the previous build can still read its history, Audio profiles and exclusions. Retry the upgrade with the same data volume and encryption key. GAPS refuses to claim an unrelated exclusion database.

On retry, GAPS merges scans recorded after rollback with the history already in SQLite. It matches scan IDs separately for each server and keeps the 50 most recent scans per history. For example, if the old build recorded scan A before the update and scan B after rollback, both appear once, with B first. GAPS also compares completion times for movie, series and episode results so an older snapshot cannot replace a newer one.

On a subsequent startup after a successful update, GAPS can remove verified JSON files and the temporary migration record. It checks the history catalog, its mirror and the saved rows before removing a history file. If the same scan ID has different contents in both formats, GAPS keeps the SQLite entry and leaves the JSON available for review. Keep a full volume backup for later manual downgrades. When GAPS is available, rerun your scans to refresh results.

Docker images are retained for rollback. Remove unused images through your normal Docker maintenance. Stopping this Compose stack stops both containers and leaves data intact. Do not delete the data or updater-state volumes unless you intend to reset the installation.

## Other installation types

Source checkouts show their branch and commit but do not modify themselves from the UI. Windows development scripts remain available; standalone Windows executable releases are discontinued. Older executable downloads remain in their historical GitHub releases.

[Back to the README](../README.md)
