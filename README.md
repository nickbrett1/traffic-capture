# traffic-capture

A traffic-capture project generated with genproj

## Capabilities

This project includes the following capabilities:

- **Doppler Secrets Management**: Integrates Doppler for secure secrets management. Enables the various MCP servers that rely on privileged tokens to access their services (e.g. Buildkite, GitHub, SonarQube).
- **AI Coding Agents**: Sets up the AI coding agents in the devcontainer: goose (config, MCP servers and spec-first recipes) plus the Antigravity CLI.
- **Container Agent**: Every generated devcontainer brings up and registers its own a2a-goose agent (`<repo>-dev`), reached over the tailnet by the LiteLLM proxy; reuses the a2a-goose GitHub release channel, so the container has the same self-update path as a host.
- **Secret Scanning (gitleaks)**: Required on every project: gitleaks scans staged changes in a pre-commit hook and the full history in CI. Free, offline, no account and no quota.
- **Docker**: Adds Docker support for containerised builds and tooling.
- **Python DevContainer**: Sets up a VS Code DevContainer with Python environment.
- **Docker Container**: Containerize the project and publish to the GitHub Container Registry (GHCR) for deployment to a NAS or self-hosted host via Docker Compose. Mutually exclusive with other deployment systems. Set `workload: batch` for a scheduled job image (runs and exits; no port, no healthcheck, no Watchtower) instead of a long-running service.
- **Buildkite Integration**: Runs CI on a self-hosted Buildkite agent instead of a metered cloud fleet. The pipeline and its GitHub webhook are created during generation, so there is no manual "set up project" step. It can coexist with an existing CI provider, so a repository can migrate without a flag day.
- **Ruff (Python code quality)**: Adds fast, zero-configuration Python linting with Ruff (rules live in pyproject.toml [tool.ruff]). Lint locally with `ruff check`. Requires a Python devcontainer. The generated CI pipeline also runs `ruff check`.
- **Dependabot**: Configures Dependabot for automated dependency updates.

## Setup

1. Clone the repository
2. Create a virtualenv and install the package with dev extras:

   ```bash
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -e ".[dev]"
   ```

3. Run the checks:

   ```bash
   ruff check src tests
   pytest -v
   ```

## Recorder

`python -m traffic_capture` pulls the 4K MJPEG stream from tiny (`http://tiny:8080/stream`)
on ryzen and writes to `/datasets/highway-traffic`:

- **Traffic stream**: `segments/YYYY/MM/DD/YYYYMMDDTHHMMSSZ.mp4` — road-band crop
  (rows 940–1480 → 3840×540), 5 fps, H.264 CRF 32, 10-minute segments, with a
  per-frame `.jsonl` sidecar and a `.json` manifest completion marker.
- **Camera-position guard** (replaces the old scheduled stills): an in-process check on
  the full frame every `CAPTURE_GUARD_INTERVAL_SECONDS` (default 3600). Baselines are kept
  per local hour of day (`CAPTURE_DISPLAY_TZ`, default `America/New_York`) under
  `guard/baselines/HH.jpg`, so each check matches the scene at a similar time of day.
  Matching runs on signed image gradients (gx, gy) with normalised cross-correlation
  over 240×240 px templates at two locked landmarks (R2, L1, below the road band),
  giving drift in 1920×1080 guard-frame pixels. A match whose peak is not clearly
  above the runner-up offset (a ridge/aperture patch) is treated as ambiguous rather
  than trusted for drift, so a soft patch cannot produce a false `moved`. If the current hour has no baseline yet, the first good frame seeds it; a
  baseline is refreshed from the current frame only on an `ok` check with drift ≤ 2 px,
  so a slow camera walk cannot be absorbed. The one exception is a lighting change: an
  `unmatched` check where every landmark still peaks within 2 px (e.g. a night baseline
  against a daylight frame) refreshes the hour's baseline and immediately re-checks, so
  the guard heals instead of staying unverified all day. `POST /guard/check` (the
  **Verify now** button on `/status`'s guard row) runs a normal check right away. No
  baselines at all (fresh volume or after
  deleting `guard/baselines/`) bootstraps from the next frame at the current hour. Drift
  over `CAPTURE_GUARD_TOLERANCE_PX` (default 8) sets `moved`, writes one evidence still
  to `guard/trips/`, and POSTs to ntfy (`CAPTURE_NTFY_URL`, topic `CAPTURE_NTFY_TOPIC`,
  default `nick-traffic-capture-9831`) on transition. `guard/latest.jpg` is a rolling
  full frame (overwritten each check) served at `/latest.jpg`. Normal operation archives
  no stills.
- **Disk policy**: day folders under `segments/YYYY/MM/DD` older than
  `CAPTURE_RETENTION_DAYS` (default 90) are pruned on an hourly sweep (0 disables).
  If free space drops below `CAPTURE_PRUNE_FREE_GB` (default 300) the oldest days are
  deleted until it recovers (never today's folder); pruning POSTs to the same ntfy
  topic. Below `CAPTURE_MIN_FREE_GB` (default 150) recording stops (`disk_low`) and a
  high-priority ntfy alert fires once on the transition; a low-priority ntfy fires on
  resume. Set `CAPTURE_PRUNE_FREE_GB=0` to disable free-space pruning. Once the
  retained data spans the full `CAPTURE_RETENTION_DAYS` window (oldest kept day is
  `retention_days - 1` days before today), a one-time default-priority ntfy fires
  (`traffic-capture: N days of data retained`); `.retention_full_Nd` in the output
  dir records it so it is not repeated. The status page shows retention progress
  (day folders retained / target, oldest day, bytes retained) refreshed each hourly
  prune sweep.
- **Reorient mode** (`/reorient`, opened from the warning button on `/status`:
  `Camera Moved` when the guard is `moved`, `Camera Unverified` when it is
  `unmatched` and cannot certify a match): a live alignment view for nudging the mount back. It
  overlays the nearest-hour baseline's edges (amber wireframe, Sobel, threshold
  adapted to the frame's own gradient distribution) on the contrast-lifted live
  guard frame by default, with a Blend/baseline-to-live slider and Live-only mode
  in the View selector, and overlays each landmark's expected vs matched position
  with per-landmark `dx`/`dy` offsets and a plain-language pan/tilt hint. At night
  a low-confidence but unambiguous match is shown as a dashed amber *tentative*
  marker with its offset and used for the hint. The recorder matches about every
  1.5 s while the page is open and updates `/reorient/status.json` plus
  `guard/reorient/latest.jpg`. Reorient checks are read-only: they never write
  baselines, trip evidence, or alerts — except the explicit **Adopt current
  framing** action (`POST /reorient/adopt`), which replaces every hourly baseline
  with the latest reorient frame when the user confirms a new intentional framing
  (useful at night when the matcher cannot certify `ok`). The mode stops on
  **Done**, when the page is left, or after 15 minutes, and an immediate normal
  guard check then refreshes `/status` (and the `camera back in place` alert on
  transition). Endpoints: `POST /reorient/start|stop|adopt`, `POST /guard/check`, `GET /reorient`,
  `/reorient/status.json`, `/reorient/current.jpg`, `/reorient/baseline.jpg`. The
  `guard/reorient/` frame is the only extra file written while the mode is active
  (unless a baseline is adopted).
- **HTTP**: `/healthz` (200/503; includes a `guard` object, never 503 for a moved camera),
  `/retention.json` (flat retention-progress payload for dashboard widgets, e.g. a
  gethomepage `customapi` tile: `days`, `percent`, `segments`, `dataset_bytes`,
  `free_bytes`, `oldest_day`, `target_reached`), `/status` (house-styled status
  page, meta-refresh 10 s). The footer shows the short image build id (`GIT_SHA`,
  baked into the image as `CAPTURE_BUILD_ID`) and build time
  (`CAPTURE_BUILD_TIME`, shown in `CAPTURE_DISPLAY_TZ` local time), so you can
  tell at a glance whether a new build is live.

## Secret scanning

Every commit is scanned for credentials by `gitleaks`, and CI scans the
**full history**. The local hook is convenience; CI is the gate you cannot skip
with `git commit --no-verify`.

```bash
scripts/setup-git-hooks.sh   # installs gitleaks and sets core.hooksPath
```

If a commit is blocked, **rotate the credential first** — a finding means it may
already be exposed. Then remove it from the staged changes and commit again.

Only for a verified false positive, add its fingerprint to `.gitleaksignore`,
which is a committed and reviewable diff. Never bypass the hook with
`--no-verify`: it leaves no record and the next commit is unscanned too.

This is detection, not storage (Doppler holds secrets) and not rotation (that is
a human step). Allowlist edits in `.gitleaks.toml` are reviewable changes on
purpose.

## Doppler

This project uses Doppler for secrets from the shared `common` project
(config `dev`) — no per-repo Doppler project is created. First use (links
the shared project and `dev` config):

```bash
doppler setup --project common --config dev
```

If your repo needs app-specific secrets that shouldn't live in the shared
`common` project, regenerate it with the doppler capability set to
`projectStrategy: "new"` to get a dedicated project.

The Doppler CLI is installed in the devcontainer — it must be on PATH for the
VS Code extension and `doppler run` to work. Auth is persisted via the host
`~/.doppler` bind-mount.

### Env-var precedence (read this if `doppler run` hits the wrong project)

Doppler resolves its target as **environment variables > `doppler.yaml` >
`~/.doppler` scoped config**. If your shell — or the session that launched
the devcontainer (e.g. an agent runtime) — exports `DOPPLER_PROJECT` /
`DOPPLER_CONFIG` / `DOPPLER_ENVIRONMENT`, those silently override this
repo's `doppler.yaml` and every `doppler` command targets the wrong
project. The devcontainer's post-create setup pins this repo's context
(`common`/`dev`) in `~/.bashrc` and `~/.zshrc` and warns at
setup if resolution still mismatches. To force the correct context manually:

```bash
unset DOPPLER_PROJECT DOPPLER_CONFIG DOPPLER_ENVIRONMENT
doppler setup --no-interactive --project common --config dev
```

## Deployment

See `deploy/README.md` for the deployment runbook (Buildkite -> GHCR ->
Watchtower -> Docker host). Deploy with:

```bash
docker compose up -d
```

## The container's agent

This devcontainer brings up its own `a2a-goose` agent, registered in the hub as
`traffic-capture-dev` - one agent per repo, so a restart reclaims the same entry
instead of adding a second one. Turns are billed through the LiteLLM proxy
configured in Doppler (`LITELLM_BASE_URL`).

```bash
scripts/agent-dev.sh start    # write secrets + config, fetch the launcher, run it
scripts/agent-dev.sh status   # running or not, the card URL, the log tail
scripts/agent-dev.sh stop     # SIGTERM, wait for a clean deregister, confirm gone
```

`start` runs from the devcontainer's post-start hook, so the agent is normally
already up when you arrive. It fails open: with no network on a first start it
prints why it did not start and leaves the project usable. Secrets come from
Doppler into `~/.config/a2a-goose/env` (mode 0600) and never into the image or
`containerEnv`.

## Generated by genproj

This project was generated using the genproj tool.
