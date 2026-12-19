# GAPS 2

**Find the movies and TV shows missing from your media library — and fill the gaps in one click.**

GAPS 2 connects to your Plex, Jellyfin, or Emby server, looks at what you own, and tells you what's missing from each collection or franchise. Own *Alien (1979)*? It flags *Aliens (1986)* and *Alien³ (1992)*. Own *Yellowstone*? It surfaces *1883* and *1923*. Then it can hand those titles straight to Radarr or Sonarr to download.

> A rewrite of the original [GAPS](https://github.com/JasonHHouse/gaps) (Gaps A Plex Server) with a Python/Flask backend and an Angular 21 frontend.

## Why GAPS 2

- **Discover gaps automatically** — point it at a library and it finds every incomplete collection (movies) and franchise (TV) for you
- **Act on them instantly** — send missing titles to Radarr/Sonarr to download, without leaving the app
- **Set it and forget it** — scheduled scans keep watch and notify you (Discord, Telegram, Email) when new gaps appear
- **Runs anywhere** — a single Docker container or local development, all from one port

## Features

**Find what's missing**
- **Multi-server support** — Plex (OAuth), Jellyfin, and Emby
- **Find missing movies** from TMDB collections, and **missing TV shows** from TheTVDB's official franchise lists
- **Find missing TV seasons and episodes** in shows already in your Plex, Jellyfin, or Emby libraries using TMDB
- **Discover similar movies and TV shows** from a title you own, using TMDB recommendations with owned/missing status
- **Unified "Missing" view** with a Movies / TV Shows toggle — browse a library, scan it for gaps, or click a single title to check just its collection/franchise
- **Find gaps by actor/actress** — search a performer (e.g. *Will Smith*) on the **Actors** page and see their full filmography split into what you own and what you're missing

**Act on the results**
- **Send to Radarr / Sonarr** — add missing movies (by TMDB id) and shows (by TheTVDB id) directly from the results
- **Filter & refine** — show/hide owned, hide future (unreleased) titles, ignore individual titles or whole collections
- **Export** gap lists to CSV/Excel

**Automate & stay informed**
- **Independent scheduled scans** for movie collections, TV franchises, and TV episodes, each with its own cadence
- **Notifications** via Discord, Telegram, and Email
- **User preferences** — default library, items per page, language, hide owned, and more

**Deploy your way**
- Responsive dark-themed UI (Angular 21 + Bootstrap 5)
- Dockerized deployment with persistent, encrypted configuration
- Automated Docker releases via GitHub Actions to Docker Hub and GitHub Container Registry
- Optional in-app switching between Stable, Develop, and a specific release

## Quick Start

### Docker

Pull from [Docker Hub](https://hub.docker.com/r/primetime43/gaps-2):

```bash
docker run -d -p 4277:4277 -v gaps2-data:/app/data primetime43/gaps-2:latest
```

The same image is also published to the [GitHub Container Registry](https://github.com/primetime43/GAPS-2/pkgs/container/gaps-2) if you prefer to pull from there:

```bash
docker run -d -p 4277:4277 -v gaps2-data:/app/data ghcr.io/primetime43/gaps-2:latest
```

The commands above and the standard Compose setup publish port `4277` for LAN access. To bind to loopback, set `GAPS_BIND_ADDRESS=127.0.0.1` in Compose or pass `-p 127.0.0.1:4277:4277 -e GAPS_BIND_ADDRESS=127.0.0.1` to `docker run`. For access outside your LAN, use an authenticating HTTPS reverse proxy with the port bound to loopback and `Host: 127.0.0.1:4277` upstream.

Set `GAPS_HTTP_PASSWORD` to enable optional HTTP Basic authentication for the `gaps` user.

Refresh the updater container to pick up updater fixes. With the updater Compose file, run `docker compose -f docker/docker-compose.updates.yml up -d --pull always --no-deps updater`. Use the same Compose project and image settings as your existing deployment. The updated helper preserves port mappings and can check readiness with the configured password.

Or use Docker Compose:

```bash
docker compose -f docker/docker-compose.yml up -d
```

The app will be available at `http://localhost:4277`.

**Development builds:** unreleased changes on the `develop` branch are published to both Docker Hub and the GitHub Container Registry on every push. Use these for testing upcoming features — they are not considered stable.

```bash
docker pull primetime43/gaps-2:develop
# or
docker pull ghcr.io/primetime43/gaps-2:develop
```

> **Persist `/app/data`.** GAPS encrypts saved settings (API keys, tokens, server URLs) in `backend/data/config.enc`. The local encryption key lives next to it as `.config.key`. Keep both files on a persistent volume so GAPS can load your settings after a container recreation. The `docker run` example above and the Compose file already mount `/app/data`. To override the key explicitly when moving between hosts or sharing a config across replicas, set the `GAPS2_CONFIG_KEY` environment variable to a Fernet key (output of `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`).

To keep the encryption key outside the data volume, mount a readable key file or Docker secret and set `GAPS2_CONFIG_KEY_FILE` to its path, such as `/run/secrets/gaps_config_key`. `GAPS2_CONFIG_KEY` takes precedence when both are set. For existing installations, use the contents of the current `.config.key` in the external file so the existing `config.enc` still decrypts.

If GAPS cannot read or decrypt `config.enc`, it stops startup and preserves the file. Restore access, restore the original key, or restore a valid backup as indicated by the startup error, then restart GAPS.

Production logs default to `INFO`. Set `GAPS2_LOG_LEVEL` to a Python logging level such as `WARNING` or `DEBUG` to override it. Credential redaction applies at every level.

Scan results, history, and exclusions are scoped to the configured media-server connection. Changing credentials creates a new scope. Legacy scan data without a verified account remains on disk. Run a new scan to populate the current connection’s results.

After changing credentials for the same media-server name and URL, open **Audio Languages** and select **Restore configurations** to bring back scan rules and schedules. A new scan populates the restored configuration’s results. Saved results and exclusions stay with the original connection.

To switch between Stable, Develop, and a specific version from **Settings > Updates**, see the [in-app release switching guide](docs/release-switching.md).

### Screenshots — v2.16.0

Captured from the running v2.16.0 app. Click an image to view it at full size.

**Dashboard** — service connections, independent movie and TV schedules, and recent scan activity.

![Dashboard with connected services, scheduled scans, recent activity, and quick actions](docs/screenshots/dashboard.png)

<details>
  <summary>Explore missing titles, actor discovery, similar movies, and scan history</summary>

**Missing movies** — browse collection gaps with ratings, filters, and Radarr actions.

![Missing movie results filtered to The Conjuring collection, with IMDb ratings and Radarr actions](docs/screenshots/missing-movies.png)

**Missing TV shows** — find franchise gaps and send missing series to Sonarr.

![Missing TV results showing NCIS franchise titles and Send to Sonarr buttons](docs/screenshots/missing-tv.png)

**Actor discovery** — compare an actor's filmography with your libraries.

![Tom Holland filmography with owned and missing movies, ratings, and library selection](docs/screenshots/actors.png)

**Similar movies** — discover recommendations from a movie you already own.

![Similar movie recommendations based on Interstellar, with ownership status and ratings](docs/screenshots/similar-movies.png)

**Scheduled scan history** — track missing-title trends and review previous runs.

![Scheduled scan history with movie and TV trends, retention controls, and recent runs](docs/screenshots/scheduled-history.png)

</details>

### Images of v2.8.0
<details>
  <summary>Click to view screenshots of version 2.8.0</summary>
<img width="1714" height="993" alt="Screenshot 2026-06-19 005444" src="https://github.com/user-attachments/assets/8ed1c95b-1b5d-4e43-be3a-4b2f83cfdc10" />
<img width="1712" height="993" alt="Screenshot 2026-06-19 005343" src="https://github.com/user-attachments/assets/a4156924-8168-4d12-a043-7948006154cf" />
<img width="1707" height="993" alt="Screenshot 2026-06-19 005600" src="https://github.com/user-attachments/assets/d9f2e4ff-5d48-4e26-bd34-afcb1f1e1b9c" />
<img width="1702" height="989" alt="Screenshot 2026-06-19 005659" src="https://github.com/user-attachments/assets/9cb8f921-8720-468c-a8d6-50ff41971be2" />
<img width="1707" height="990" alt="Screenshot 2026-06-19 005723" src="https://github.com/user-attachments/assets/e4c5f9c7-569f-4b00-95b7-8ea85e7b4b2f" />
<img width="1707" height="992" alt="Screenshot 2026-06-19 010229" src="https://github.com/user-attachments/assets/0e5e8222-78d2-490c-82c3-3042cb9c20e9" />
</details>

### Images of v2.1.0
<details>
  <summary>Click to view screenshots of version 2.1.0</summary>
<img width="1670" height="618" alt="image" src="https://github.com/user-attachments/assets/0d17e565-1fe0-4b0d-a297-f389a40eb806" />
<img width="1187" height="263" alt="image" src="https://github.com/user-attachments/assets/ec18a8de-f842-453d-843c-4e6122ab1aab" />
<img width="1529" height="442" alt="image" src="https://github.com/user-attachments/assets/c956ba5e-2268-4710-b71c-d8e1a3e31489" />
<img width="1517" height="628" alt="image" src="https://github.com/user-attachments/assets/ecd2f78c-23e6-4c37-a89c-3d06ad31f276" />
<img width="1535" height="987" alt="image" src="https://github.com/user-attachments/assets/9208cd60-eef1-4458-8df4-5671569b3cf1" />
</details>
  
### Development

See the [development guide](docs/development.md) for prerequisites and local setup.

## Usage

1. Go to **Settings > TMDB** and enter your TMDB API key (required for movies)
2. *(Optional, for TV)* Go to **Settings > TheTVDB** and enter your free TheTVDB API key
3. Go to **Settings > Plex/Jellyfin/Emby** and connect your media server
4. Go to **Missing**, choose **Movies** or **TV Shows**, pick a library, and click **Scan for Gaps** — or click a single title to check just its collection/franchise
5. Go to **Actors**, search an actor or actress, and see which of their movies you own vs. are missing
6. *(Optional)* Configure **Radarr** and/or **Sonarr** in Settings to send missing titles straight to your downloaders
7. *(Optional)* Configure **scheduled scans** (separate cadences for movies and TV) and **notifications** in Settings

### Email notifications

In **Settings > Notifications**, choose **STARTTLS** (commonly port 587), **Implicit TLS** (commonly port 465), or **No encryption** for an unauthenticated relay. Set the port separately to match your server. Save the settings before sending a test. Both tests and scheduled notifications verify the SMTP certificate and hostname when TLS is enabled. For a private CA, add its certificate to the trust store used by GAPS.

Existing settings without a security mode use STARTTLS, except unauthenticated port 25 relays, which keep their plaintext connection. If your existing port 25 server uses authentication, it now needs STARTTLS. Switch to a TLS-capable endpoint or clear both credentials for an unauthenticated relay. Re-enter credentials after changing the host or port, and re-enter the password after changing the username.

### Custom TV franchise lists

In **Missing > TV Shows**, click a show in your library. If TheTVDB has no official franchise list for it, choose from up to 25 custom lists associated with the show, ranked by TheTVDB popularity. Selecting a list finds its missing TV shows across your selected libraries; **View list on TheTVDB** lets you inspect the list. Movies in mixed lists are excluded. The selection applies to that lookup and resets when you leave it. Library and scheduled scans continue to use official franchise lists.

### Radarr destinations

For Radarr and Sonarr, enter the final server URL in Settings, including any reverse-proxy base path. GAPS reports redirects as connection errors. Re-enter the API key when you change the server URL.

In **Settings > Radarr > Library root folders**, map each movie library to the corresponding root folder configured in Radarr. Choose the path as Radarr sees it, even if Plex uses a different Docker mount path. Mappings are saved separately for each media-server type, server name, and library name; update them if you rename a server or library.

Additions from **Missing**, **Actors**, and **Similar Movies** use the selected libraries' mapping, then decade routing (if enabled), then the default root folder. If selected libraries have different mappings, or mix mapped and unmapped libraries, select libraries with the same destination or update their mappings in Settings. Multiple libraries mapped to the same root can route automatically. A missing or inaccessible mapped folder produces an error rather than sending the movie elsewhere.

Saved scans restored from disk do not retain server identity, so their automatic routing uses decade/default settings. Default tags apply regardless of the destination.

### Similar movies and TV shows

In **Similar**, choose **Movies** or **TV Shows**, select the libraries to check, and pick a title you liked. Each mode remembers its library selection. Recommendations come from TMDB; movie rating and vote filters can use either TMDB or IMDb, while TV uses IMDb, with ascending or descending sorting.

TV seeds can have a TMDB, TVDB, or IMDb series ID. GAPS resolves external IDs through TMDB and matches ownership across those IDs and title/year. **Send to Sonarr** requires a TVDB mapping; shows without one remain visible. Similar TV recommendations use your existing TMDB API key and do not require a separate TheTVDB API key.

### TV library completeness

Open **Missing > TV Episodes**, select your libraries, and run a scan. GAPS matches shows using the media server's TMDB ID or an exact IMDb lookup through TMDB. It compares season and episode numbers within each library, skips future and undated episodes, and reports how many shows couldn't be checked. Series using a different episode order from TMDB can show discrepancies.

Search by show name or filter by library. Select an incomplete show to see its aired episodes by season, with **All**, **Owned**, and **Missing** views. You can exclude a show, season, or missing episode across the server's libraries and restore it under **Exclusions**.

Set a cadence under **Settings > Schedule > Schedules > TV episodes**. When email notifications are enabled, each completed scheduled scan sends the number of incomplete shows.

### Sonarr destinations and tags

In **Settings > Sonarr**, select **Default tags** from the tags already defined in Sonarr and map your TV libraries under **Library root folders**. Tags are applied to every series added from GAPS. Refresh the tag list after creating tags in Sonarr, and use **Save Defaults** to save your selections.

TV additions from **Missing**, **Actors**, and **Similar** use the selected libraries' mapping, then the default root folder. For conflicting or partially mapped library selections, select libraries with the same destination or update their mappings in Settings. Mappings are scoped to the media-server type, server name, and library name, and use paths as Sonarr sees them. Missing or inaccessible mapped folders produce an error. Restored scans without server identity use the default.

> **TheTVDB API key:** create a free key on your [TheTVDB dashboard](https://thetvdb.com/dashboard/account/apikey). Some keys are tied to the *User Subscription* funding model and require your subscriber PIN; if so, GAPS will tell you, and you can enter the PIN on the TheTVDB settings page.

## License

This project is licensed under the GNU General Public License v3.0. See [LICENSE](LICENSE) for details.
