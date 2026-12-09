# Subreddit Sounds

**Turn what music subreddits are posting into Spotify playlists that stay fresh on their own.**

Point Subreddit Sounds at one or more subreddits and it keeps Spotify playlists
stocked with the tracks those communities are sharing, refreshed automatically.
Run as many playlists as you like, each fed by its own subreddits and with its
own filters and schedule. It's self-hosted: one Docker container, a SQLite file,
and a small web admin console. No config files and no API keys on disk;
everything is set up in the browser on first run.

> **Live example:** a public playlist this keeps updated automatically →
> [open in Spotify](https://open.spotify.com/playlist/1UXnaj6qDYSoQW4745cndy)

## What it does

For each playlist, on its own daily schedule, Subreddit Sounds:

1. **Pulls the top posts** from that playlist's subreddit(s) (comma-separate
   several), via the Reddit API. Reddit shut down its public RSS feeds in
   November 2026, so this now needs approved Reddit API credentials (see
   Requirements). Earlier versions read RSS, or the OAuth API if you added
   credentials.
2. **Resolves each post to a Spotify track.** Direct Spotify links are taken
   as-is; YouTube links get their title and artist parsed (using the channel as
   an artist hint) and searched on Spotify. Results are filtered by genre and
   minimum duration, and full-album links are skipped.
3. *(Optional)* also pulls **Bandcamp** new releases by tag.
4. **Reconciles the playlist to the latest N tracks** (default 25): adds the
   new finds and trims the oldest, so you get a rolling, always-current playlist
   instead of an ever-growing dump.

Run several playlists at once, each with its own subreddits, genre filter, size
cap, and run time. Everything runs through a web admin console: a first-run
**setup wizard**, a **Playlists** page to manage each sync target, per-playlist
**Preview / Run now**, **run history** with full per-run logs, an optional
per-playlist **block-list** (so tracks you delete by hand stay gone), and an
optional **failure webhook** (Discord/Slack/ntfy/Apprise).

## How it works

```
subreddit(s) ──▶ fetch top posts ──▶ resolve links to Spotify tracks ──▶ reconcile playlist
  (Reddit API)     (+ Bandcamp tags)   (direct links + YouTube matching)   (add new / trim to cap)
```

- **Scheduler:** an in-app cron job per playlist (APScheduler); each playlist
  runs at its own daily time, in a shared timezone. Reddit requests are paced
  process-wide to stay within rate limits when several playlists sync.
- **Storage:** SQLite in a mounted volume. Your Reddit/Spotify credentials and
  all settings live in the database, never in the repo or image.
- **Sessions:** the cookie-signing key is auto-generated and persisted to the
  data volume on first run, nothing to configure.

## Screenshots

**Dashboard**: status, next scheduled run, and manual controls:

![Subreddit Sounds dashboard](screenshots/dashboard.png)

**Run history**: every sync with its full log:

![Subreddit Sounds run history](screenshots/runs.png)

## Requirements

- A working **Docker** install. New to Docker? See Docker's
  [official install docs](https://docs.docker.com/engine/install/) or
  DigitalOcean's
  [How To Install and Use Docker](https://www.digitalocean.com/community/tutorials/how-to-install-and-use-docker-on-ubuntu-22-04)
  guide first.
- A **Spotify** account (you connect it from the admin console).
- **Reddit API** credentials (a client ID and secret) to read subreddits.
  Reddit shut down its public RSS feeds in November 2026, and new API access
  now needs Reddit's approval. See
  **[Getting Reddit API access](docs/reddit-api-access.md)** for the
  step-by-step, including what to put on Reddit's request form. Without
  credentials, only Bandcamp sources work.

## Quick start (prebuilt image)

Once a release has been published, the fastest path is to pull the multi-arch
image (amd64 + arm64, so it runs on a Raspberry Pi too) and run it, no clone or
local build needed. (No release yet? Build from source with either option below.)

```bash
docker run -d \
  --name subreddit-sounds \
  --restart unless-stopped \
  -p 8000:8000 \
  -v subreddit-sounds-data:/app/data \
  ghcr.io/techbytaylor/subreddit-sounds:latest
```

Then open `http://localhost:8000/` and complete the setup wizard. To serve on
another host port, change the left side of `-p` (e.g. `-p 9000:8000`).

Prefer to build from source? Use one of the two options below.

## Quick start (Docker Compose)

```bash
git clone https://github.com/techbytaylor/subreddit-sounds.git
cd subreddit-sounds
docker compose up -d --build
```

Then open `http://localhost:8000/` and complete the setup wizard.

To serve on a different host port: `APP_PORT=9000 docker compose up -d --build`.

## Quick start (docker run)

```bash
docker build -t subreddit-sounds .
docker run -d \
  --name subreddit-sounds \
  --restart unless-stopped \
  -p 8000:8000 \
  -v subreddit-sounds-data:/app/data \
  subreddit-sounds
```

Change the left side of `-p` (e.g. `-p 9000:8000`) to serve on another port.

## First-run setup

1. Open the app; the first visit redirects you to `/setup`. **Moving from
   another install?** Use *Restore from backup* there instead (see
   [Moving to a new host](#moving-to-a-new-host)).
2. Create your **admin login**, enter your **Spotify app** Client ID and Secret,
   and pick a timezone. Add Reddit API credentials here or later in Settings;
   without them subreddits can't be read (Reddit's RSS feeds shut down in Nov 2026).
   Setup only connects things; it doesn't create a playlist.
3. You're signed in and taken to the dashboard. Click **Connect Spotify**.
   > **Connecting Spotify:** if your Spotify redirect/callback URI is a loopback
   > address (`http://127.0.0.1:8000/callback`), you must complete the Spotify
   > connection from a browser on the same machine that runs the app, so the
   > callback resolves back to the app. On a headless server, tunnel it first:
   > `ssh -L 8000:localhost:8000 user@host`, then open `http://127.0.0.1:8000`
   > on your own computer. You only need to connect once; the token is stored on
   > the server, so afterwards you can administer the app from any computer.
4. Under **Playlists**, add a playlist: paste its **playlist ID** (or the whole
   share link), choose the **subreddit(s)**, **schedule**, and any **filters**
   (genre, playlist cap, Bandcamp tags, block-list).
5. Hit **Run now** to do a first sync, or wait for the daily job.

That's it: no `.env`, no secrets on disk.

## Updating

Your database and secret key live in the data volume, so they survive upgrades.
Two things about Docker catch people out here:

- **Updating always replaces the container.** A container can't have its image
  swapped; that reference is fixed when it's created. So `docker pull` alone
  changes nothing until you recreate the container, and the "new container" you
  end up with is the update, not a mistake.
- **Stick to the way you installed.** Compose and `docker run` use *different*
  volumes, so switching between them points the app at an empty database and it
  looks like a fresh install (your old data is still in the other volume, intact).
  Compose stores its volume as `<project>_subreddit_sounds_data`, while the
  `docker run` commands below use `subreddit-sounds-data`. Check yours with
  `docker volume ls | grep sounds`, and pass `-v <that name>:/app/data` if you do
  need to move a Compose install onto plain `docker run`.

**Prebuilt image (recommended):** pull the new `:latest` and recreate the container.

```bash
docker pull ghcr.io/techbytaylor/subreddit-sounds:latest
# rm -f handles a running, stopped, or already-removed container in one step.
docker rm -f subreddit-sounds
docker run -d \
  --name subreddit-sounds \
  --restart unless-stopped \
  -p 8000:8000 \
  -v subreddit-sounds-data:/app/data \
  ghcr.io/techbytaylor/subreddit-sounds:latest
```

Removing the container does not touch the named volume, so the database and
secret key carry over to the replacement.

If `docker run` reports **"container name is already in use"**, one still exists
under that name; `docker rm -f subreddit-sounds` clears it. If it was already the
new image and you only need it running again, `docker start subreddit-sounds` is
enough. Check which image a container is on with
`docker inspect --format '{{.Config.Image}}' subreddit-sounds`.

New images are published automatically for each tagged release. To pin a version
instead of tracking `latest`, use a tag like `:0.3.0`.

**Docker Compose (prebuilt image):** `pull` fetches the new release, and
`up -d` recreates the container with it.

```bash
docker compose pull
docker compose up -d
```

To pin a version: `TAG=0.3.0 docker compose up -d`.

Note that `docker pull` on its own never changes a *running* container, with or
without Compose: you always have to recreate it, which is what `up -d` does once
the new image is present.

Prefer to build from source? Use one of the options below.

**Docker Compose (from source):**

```bash
git pull
docker compose up -d --build
```

**docker run:**

```bash
git pull
docker build -t subreddit-sounds .
docker stop subreddit-sounds && docker rm subreddit-sounds
docker run -d \
  --name subreddit-sounds \
  --restart unless-stopped \
  -p 8000:8000 \
  -v subreddit-sounds-data:/app/data \
  subreddit-sounds
```

Recreating the container is expected; nothing persistent lives inside it.

**Knowing when to update:** the admin console shows a banner when a newer
GitHub release exists. It checks GitHub's public releases API about once a day,
sends nothing about you or your playlists, fails silently when offline, and can
be turned off under **Settings → Notifications**.

**Automatic updates:** the app deliberately can't upgrade itself from the GUI.
Doing that would mean mounting the Docker socket into the container, which gives
a web app root-equivalent control of the host. If you want hands-off upgrades,
run [Watchtower](https://github.com/nicholas-fedor/watchtower) next to it, scoped
to this one container:

```bash
docker run -d --name watchtower --restart unless-stopped \
  -v /var/run/docker.sock:/var/run/docker.sock \
  nickfedor/watchtower subreddit-sounds --interval 86400
```

Note the image is `nickfedor/watchtower`, the maintained fork. The original
`containrrr/watchtower` was archived in December 2025 and its last release
predates Docker 28, so it gets no security patches and is reported to break
against newer Docker API versions. Flags, environment variables and labels are
unchanged between the two, so an existing install only needs the image swapped.

## Configuration

All configuration is done in the admin console and stored in the database, split
into per-playlist and global settings:

- **Playlists** (the *Playlists* page): add any number of sync targets. Each has
  its own playlist ID, subreddit(s), genre filter, size cap, daily run time,
  optional Bandcamp tags, and an optional block-list that keeps tracks you delete
  by hand from being re-added.
- **Genre filter**: Spotify describes artists with thousands of very specific
  genre names (`melodic death metal` and `death metal` are both real and behave
  differently), so there is nothing useful to type here. Instead, hit *Scan my
  subreddits for genres* on a playlist: it resolves recent posts, looks up the
  genre Spotify actually assigns each matched artist, and gives you a checklist
  with track counts. Two switches make the rest explicit: *include sub-styles*
  (ticking `death metal` also accepts `melodic death metal`) and whether to allow
  artists Spotify hasn't classified at all, which is a sizeable share of smaller
  ones. Scanning is read-only and never touches the playlist.
- **Bandcamp tags** are picked from Bandcamp's own discover taxonomy rather than
  typed; if you do type one, it's checked against Bandcamp's tag list when you
  save, so a typo can't silently sync nothing. Refresh the vendored list with
  `python scripts/refresh_bandcamp_taxonomy.py`.
- **Global settings** (the *Settings* page): Spotify and Reddit credentials,
  Reddit sort/timeframe, minimum track duration, timezone, a scheduled-sync
  on/off switch, and an optional failure-notification webhook.

The only optional environment variables (rarely needed) are `APP_PORT`,
`DATABASE_URL`, and `SECRET_KEY`; pass them with `-e` / `environment:` if you
want to override a default.

## Data & backups

Everything persistent lives in the data volume (`/app/data`): the SQLite
database and the auto-generated secret key. Back the database up regularly:

```bash
docker cp subreddit-sounds:/app/data/subreddit-sounds.db ./subreddit-sounds-backup-$(date +%Y%m%d).db
```

Your data is untouched across image rebuilds and upgrades.

You can also download the same thing from the app: **Settings → Backup &
restore → Download full backup (.db)**. It's a consistent snapshot taken while
the app runs, and it includes your credentials, so store it securely. The
**Export settings (.json)** option there carries only settings and playlists
(block-lists included), not run history or cached matches.

### Moving to a new host

1. **Stop the old container first** (`docker stop subreddit-sounds`). Never
   run both at once: both would sync the same playlists.
2. Then either:
   - **Restore a full backup at setup (simplest).** Download a full backup from
     the old install's Settings, start the new install, and on its setup page
     choose *Restore from backup*. You land on the login page and sign in with
     your old login; playlists, block-lists, history and the Spotify connection
     all come across.
   - **Or copy the data volume.** On the old host:
     `docker run --rm -v subreddit-sounds-data:/d -v "$PWD":/b alpine tar czf /b/ss-data.tgz -C /d .`
     Copy `ss-data.tgz` across, then on the new host, before first start:
     `docker run --rm -v subreddit-sounds-data:/d -v "$PWD":/b alpine tar xzf /b/ss-data.tgz -C /d`.
     This also carries the session secret key, so existing logins stay valid.
3. The Spotify redirect URI comes across unchanged. You normally don't need to
   reconnect, because the stored token works from any host. If you ever do and
   it's a loopback URI (`http://127.0.0.1:8000/callback`), use the SSH tunnel
   described under [First-run setup](#first-run-setup).

## Security

- The session key is auto-generated and persisted on first run; keep the
  `data/` volume private, since it holds that key and the database.
- Set your admin credentials in the setup wizard.
- For internet-facing deployments, put it behind a reverse proxy (e.g. Nginx)
  with TLS rather than exposing port 8000 directly.
- All API secrets live in the database volume, never in the repo or image.

## Development

```bash
pip install -r requirements-dev.txt   # runtime deps + pytest and ruff
uvicorn app.main:app --reload          # nothing to configure; a secret key is generated on first run
pytest
ruff check . && ruff format --check .
```

The production image installs only `requirements.txt`; `requirements-dev.txt`
adds the test and lint tooling on top for local development and CI.

## License

[MIT](LICENSE)
