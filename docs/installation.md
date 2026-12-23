# AICampus — Installation

All setups in detail: Docker (single machine), production with nginx + HTTPS,
compute agents (local/remote, multi-server), SSH tunnels, GPU, backups.

> The **quick start** (Docker, single machine) is in the
> [main README](../README.md). This document covers production and
> everything else.

## Overview: deployment modes

| Mode | What runs where | Use case |
|---|---|---|
| **A. Docker** | AICampus + compute agent in one `docker compose` stack on ONE machine | Default: small courses, small workspace tasks |
| **B. Multi-server** | Like A, plus further agents on compute servers (as Docker containers), connected via SSH tunnels | GPU training, scaling |

The compute agent always exposes the same API (`/health`, `/workspaces`,
`/assets`, `/tasks/{course}/{task}/init-build`, …). AICampus knows the
engines from the **engine registry** in the admin console
(Compute / Workspace): name, URL, key and GPU access (checkboxes for the GPUs
reported by the engine; default: all). All containers of an engine start
with the allowed GPUs. **Routing:** first healthy engine of the task's engine
pool; no healthy engine → clear error, no silent fallback.

Workspace tasks are **always available** (no feature flag) — without a
reachable engine the views degrade gracefully (run/submit disabled); all
other task types keep working.

---

## 1. Requirements

- Linux (Debian/Ubuntu recommended) with **Docker + Docker Compose v2**.
- An **OpenAI-compatible LLM endpoint** ([configuration](configuration.md#llm)),
  ideally with a vision-capable model.
- For workspace tasks: Docker on the agent's host (in mode A the same host);
  for GPUs additionally `nvidia-container-toolkit`.
- Optional: LDAP server or OIDC identity provider for university accounts.

## 2. Docker installation (AICampus + agent, single machine)

```bash
cd AICampus
cp .env.example .env    # set LLM_*, SECRET_KEY, DEBUG=false, COMPUTE_AGENT_KEY=<random>
export COMPUTE_AGENT_KEY=<same value as COMPUTE_AGENT_KEY in .env>
docker compose -f deploy/compose.local.yml up --build -d

docker compose -f deploy/compose.local.yml logs -f aicampus        # web app
docker compose -f deploy/compose.local.yml logs -f compute-agent   # agent
```

Notes:

- AICampus: `http://<host>:8000`. The port binds to `127.0.0.1` by default —
  change it to `"8000:8000"` in `compose.local.yml` for LAN access without
  TLS; for production see section 3.
- First login: `admin` / `admin` — change the password immediately.
- Agent: reachable only inside the Compose network
  (`http://compute-agent:8700`) and optionally on `127.0.0.1:8700` of the host.
  The compose file sets `COMPUTE_AGENT_URL=http://compute-agent:8700`, so the
  agent is used automatically as engine "local". As soon as you register
  global engines in the admin console, register this one there as well with
  exactly that URL (`http://127.0.0.1:8700` does **not** work from inside the
  container).
- `AGENT_KEY` is passed via **shell export or `deploy/.env`** — Compose
  interpolation does **not** read `env_file`.
- The agent controls the **host's Docker daemon** (docker.sock mount):
  workspace containers, volumes and images live on the host. It also mounts
  `/var/lib/docker/volumes` for the disk quota watchdog and sleep backups.
- `data/` is mounted as a volume (`/app/data`) — database, uploads,
  workspaces, submissions.
- **GPU:** install `nvidia-container-toolkit` on the host. The agent reports
  the available GPUs via health; GPU access is chosen per engine in the
  engine UI (checkboxes; default all, "none" = CPU only).

### Development mode (live code + auto-reload)

`deploy/compose.dev.yml` is an overlay that bind-mounts the repo into the
AICampus container and starts uvicorn with `--reload`:

```bash
docker compose -f deploy/compose.local.yml -f deploy/compose.dev.yml up -d aicampus
```

- Python changes → the app restarts automatically; templates, CSS, JS and
  `i18n/*.json` take effect immediately (`AICAMPUS_DEV=1` derives the static
  `?v=` from the file mtime).
- No `--build` needed — only after `requirements.txt` changes or on the very
  first setup: `… up -d --build aicampus`.
- `compute-agent` is not affected (rebuild it with `--build compute-agent`).
- Back to normal mode: `docker compose -f deploy/compose.local.yml up -d aicampus`.

### Development without Docker (optional)

```bash
cd AICampus
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # set the LLM endpoint and secrets
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

Without a compute agent, workspace tasks degrade gracefully; all other task
types work.

## 3. Production: nginx + HTTPS (in front of the container)

In production, **nginx on the host** sits in front of the AICampus container
(`127.0.0.1:8000`) and handles:

- **TLS termination** (Let's Encrypt via certbot) + HTTP→HTTPS redirect
- **`/static/` directly from nginx** — the app appends a content hash
  (`?v=`) to asset URLs, so a one-year cache is safe
- **`/media/` + `/avatars/` directly from nginx** (unguessable UUID file
  names) — bypasses Python/DB; without it, dozens of image requests per
  media search would flood the app's connection pool
- **Preview subdomains** (`*.DOMAIN`) for workspace web UIs: deliberately
  without `X-Frame-Options` (iframe), `proxy_buffering off` + long timeouts
  (SSE/WebSockets)

Set `PUBLIC_DOMAIN` in `.env` so that URLs shown in the UI (e.g. the MCP URL)
use the public domain.

### 3.1 Set up the site

The template is [`deploy/nginx.example.conf`](../deploy/nginx.example.conf) —
replace the placeholders `DOMAIN` and `REPO_PATH`. `REPO_PATH` is the path of
the AICampus repo **on the host** (the directory containing `static/` and
`data/`) — nginx serves `static/` from the repo, not from the image, so it is
up to date after every `git pull`.

```bash
sudo cp deploy/nginx.example.conf /etc/nginx/sites-available/aicampus
sudo nano /etc/nginx/sites-available/aicampus   # replace DOMAIN + REPO_PATH
sudo ln -s /etc/nginx/sites-available/aicampus /etc/nginx/sites-enabled/
sudo nginx -t
```

### 3.2 Obtain a certificate

**Without preview subdomains** (simplest, HTTP-01 — certbot places the
challenge via the nginx site automatically):

```bash
sudo certbot --nginx -d aicampus.uni.example.edu
```

**With preview subdomains** a **wildcard certificate** (`*.DOMAIN`) is
required — only possible via **DNS-01**, see section 3.3.

Afterwards, either way:

```bash
# Check the certificate path (certbot prints it; if it differs from
# /etc/letsencrypt/live/DOMAIN/, adjust the site) and:
sudo nginx -s reload
```

Certbot renews certificates automatically (systemd timer `certbot.timer`;
check with `systemctl list-timers | grep certbot`) — **except** those issued
with `--manual`, see 3.3.

### 3.3 Preview subdomains: wildcard DNS + certificate via DNS-01

**What it is:** every workspace web UI (Jupyter, student web apps, noVNC) can
run on its own subdomain: `https://<task>-<port>-<user>-<h6>.<base domain>/`.
The label contains a 6-character tag (`<h6>`) derived from `SECRET_KEY`, so
subdomains cannot be guessed. Authentication still uses the `access_token`
cookie (set on the subdomain via a 60-second one-time ticket). Enable it with
`PREVIEW_BASE_DOMAIN` in `.env`
([configuration.md](configuration.md#server--database)); without it, previews
run same-origin via `/preview/…` and **no** wildcard certificate is needed.

**Why wildcard:** the label is dynamic per task/port/user — one certificate
per preview app is impossible (dynamics + Let's Encrypt rate limits). A single
`*.DOMAIN` certificate covers all of them. Note: `*.DOMAIN` does **not** cover
the base domain itself → the certificate needs both names
(`-d DOMAIN -d *.DOMAIN`).

**Why DNS-01:** Let's Encrypt issues wildcard certificates only via the
**DNS-01 challenge**: certbot has a TXT record `_acme-challenge.DOMAIN`
created in your DNS zone (the same record for `DOMAIN` and `*.DOMAIN`).

**Prerequisite (DNS zone):**

```dns
# Wildcard record so the preview subdomains resolve to the server:
*.aicampus.uni.example.edu.   IN   A   <server IP>
```

**Option A (recommended): DNS plugin — automatic renewal.**
certbot sets the TXT record itself via a DNS API. For your own BIND/PowerDNS
(typical at universities) use the `dns-rfc2136` plugin (RFC 2136 update with
a TSIG key):

```bash
sudo apt install python3-certbot-dns-rfc2136   # or: pip install certbot-dns-rfc2136
```

**1) Allow the TSIG key on the DNS primary** (DNS admin). The `update-policy`
should only allow TXT records below `_acme-challenge.*`:

```text
# named.conf
key "acme-update" {
    algorithm   hmac-sha256;
    secret      "<TSIG secret>";
};

# inside the zone definition:
    update-policy {
        grant "acme-update" self +subdomain _acme-challenge . TXT;
    };
```

**2) Create the credentials file** (key name/secret from the DNS admin;
**never commit it**):

```ini
# /etc/letsencrypt/dns-rfc2136.ini   (chmod 600)
dns_rfc2136_server = <DNS primary IP>    # IP, not a host name!
dns_rfc2136_port = 53
dns_rfc2136_name = <TSIG key name>
dns_rfc2136_secret = <TSIG secret>
dns_rfc2136_algorithm = HMAC-SHA256
```

**3) Issue the certificate** (also writes the renewal config):

```bash
sudo certbot certonly --authenticator dns-rfc2136 \
    --dns-rfc2136-credentials /etc/letsencrypt/dns-rfc2136.ini \
    -d DOMAIN -d *.DOMAIN
```

Test renewal before relying on it: `certbot renew --dry-run --force-renewal
--cert-name DOMAIN --no-random-sleep-on-renew` (creates real TXT records and
removes them afterwards; without `--no-random-sleep-on-renew`, `renew`
sleeps up to ~7.5 min in non-interactive mode). The property names in the
credentials file differ between plugin versions (`tsig_*` vs.
`name`/`secret`) — check the plugin source if in doubt.

To let nginx pick up renewed certificates, add a line to the renewal config
(`/etc/letsencrypt/renewal/DOMAIN.conf`):
`deploy_hook = /usr/sbin/nginx -s reload`.

For provider DNS there are equivalent plugins (`dns-cloudflare`,
`dns-google`, `dns-ovh`, …) — same procedure.

**Option B: manual — no automatic renewal.**
Without a DNS API, certbot asks for the TXT value interactively; you create
the record yourself and confirm:

```bash
sudo certbot certonly --manual --preferred-challenges dns \
    -d aicampus.uni.example.edu -d *.aicampus.uni.example.edu
```

A certificate issued this way is **not renewed automatically** — repeat the
command manually every ~2 months (or switch to option A).

## 4. Mode B — multi-server (compute servers + SSH tunnel)

### 4.1 Prepare a compute server (once per server)

For dedicated compute servers without AICampus there is
`deploy/compose.compute-only.yml` — the agent runs as a container and
controls the **host's Docker daemon** (docker.sock mount).
`deploy/install_compute_host.sh` installs Docker + NVIDIA Container Toolkit on
Ubuntu 22.04 (adjust the user name in the script first).

```bash
# On the compute server (any Linux):
# 1) Install Docker (GPU: + nvidia-container-toolkit)
# 2) Fetch the repo (sparse — agent code only, no backend):
git clone --filter=blob:none --no-checkout https://github.com/wandeln/AICampus.git
cd AICampus && git sparse-checkout set compute_agent deploy && git checkout main
# 3) Store the key — exactly the key entered for this engine in the
#    engine registry of the AICampus server:
sudo sh -c 'echo "AGENT_KEY=<key>" > deploy/.env && chmod 600 deploy/.env'
# 4) Start:
docker compose -f deploy/compose.compute-only.yml up -d --build
curl -s http://127.0.0.1:8700/health   # without token: 401 = auth active (good)
```

**GPU servers:** in addition to the nvidia-container-toolkit on the host
(`sudo nvidia-ctk runtime configure --runtime=docker`), start with the GPU
overlay so the agent reports its GPUs to the engine UI:

```bash
docker compose -f deploy/compose.compute-only.yml \
               -f deploy/compose.compute-only.gpu.yml up -d --build
```

Without `AGENT_KEY` the agent container refuses to start (intentional).
GPU/queue parameters (`GPU_ENABLED`, `GPU_MAX_JOBS`, …) can be set in
`deploy/.env` or in the compose file. Set `AICAMPUS_URL` to enable sleep
backups (idle workspace volumes are moved to the AICampus server and
restored when the student returns).

**Updates:** `bash deploy/compute-agent-update.sh` pulls new commits and
rebuilds the agent image only if `compute_agent/` actually changed. The agent
reports its version (content hash of its source) via `/health`; the engine UI
(admin console, course settings, task editor) shows a green version badge
while the agent is current, otherwise an "outdated" warning.

The agent binds to `127.0.0.1:8700` — the target of the SSH tunnel in 4.2.

### 4.2 SSH tunnel on the AICampus server

```bash
# Key + public key on the compute server (user aicampus)
sudo ssh-keygen -t ed25519 -f /etc/aicampus/compute_ssh_key -N ""
sudo ssh-copy-id -i /etc/aicampus/compute_ssh_key.pub aicampus@compute-server-1

# Unit: replace COMPUTE_HOST, change the local port (8701) for further servers
sudo cp deploy/aicampus-compute-tunnel.service /etc/systemd/system/
sudo nano /etc/systemd/system/aicampus-compute-tunnel.service   # COMPUTE_HOST → host name
sudo systemctl daemon-reload && sudo systemctl enable --now aicampus-compute-tunnel

# Test: agent behind the tunnel
curl -s http://127.0.0.1:8701/health
```

Several compute servers: one tunnel unit per server (local ports 8701,
8702, …).

**Important with Docker** (AICampus runs in a container): the container
cannot reach the tunnel via `127.0.0.1` — bind the tunnel to `0.0.0.0:8701`
instead (adjust the unit) and, with UFW active, allow the Docker subnets (as
for the LLM tunnel in section 5):

```bash
sudo ufw allow from 172.17.0.0/16 to any port 8701 proto tcp
sudo ufw allow from 172.18.0.0/16 to any port 8701 proto tcp
```

The registry URL for this engine is then `http://host.docker.internal:8701`
(`extra_hosts: host.docker.internal:host-gateway` is already set in
`deploy/compose.local.yml`).

### 4.3 Registry in the admin console

Admin console → **Compute / Workspace**:

```
Name: local       URL: http://compute-agent:8700
Name: compute-1   URL: http://host.docker.internal:8701   Key: …
Name: compute-2   URL: http://host.docker.internal:8702   Key: …
```

Each engine has a test button and GPU checkboxes (GPUs reported by the
engine; default all, "none" = CPU only). Changes are saved immediately. The
status area shows the health of all engines (30-second cache). Image specs
(the Docker images of workspace tasks) are managed on the same page; there is
no manual installation — the image is built automatically on a task's engines
when the workspace task is saved. Each engine row lists its images (delete to
free up space). Courses can add their own engines in the course settings.

### 4.4 Operational checks

- **Tunnel down?** Engine shows red; workspace tasks stay visible, run/submit
  are disabled ("compute server not reachable"). The tunnel recovers by
  itself (`Restart=always` + `ServerAliveInterval`); AICampus does not need a
  restart.
- **Agent restarted?** Workspaces (volumes) are kept; jobs that were running
  are marked "killed" in the UI.
- **Image spec changed?** New content hash → new tag → only changed layers
  are rebuilt on the next install.

## 5. Reaching the LLM via SSH (LLM tunnel service)

If the LLM server is in another network or behind a firewall (e.g. vLLM on a
university GPU server with only SSH open), set up an SSH local port forward
as a **systemd service** — survives reboots, restarts automatically:

```bash
# 1) Create an SSH key (if needed) and copy the public key to the LLM server
ssh-keygen -t ed25519 -C "aicampus-llm-tunnel"
ssh-copy-id user@llm-server

# 2) Create the systemd service (key auth, no password prompt)
sudo tee /etc/systemd/system/aicampus-llm-tunnel.service > /dev/null << 'EOF'
[Unit]
Description=AICampus LLM SSH tunnel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=<local user>
ExecStart=/usr/bin/ssh -N -o BatchMode=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes -L 0.0.0.0:8001:localhost:8001 user@llm-server
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# 3) Enable
sudo systemctl daemon-reload
sudo systemctl enable --now aicampus-llm-tunnel

# 4) Check: the port must be listening
ss -tln | grep 8001
```

Then use the local tunnel port as the endpoint in `.env`:

```bash
LLM_API_URL=http://localhost:8001/v1
```

**Important with Docker** (AICampus runs in a container):

1. The container reaches the host not via `localhost` but via
   `host.docker.internal` (`extra_hosts: host-gateway`, already set in
   `deploy/compose.local.yml`) → `LLM_API_URL=http://host.docker.internal:8001/v1`.
   The tunnel must listen on the **bridge IP** of the Compose network (e.g.
   `-L 172.18.0.1:8001:localhost:8001`, check with `docker network inspect`)
   or on `0.0.0.0`.
2. If **UFW** is active on the host, traffic from containers to unpublished
   ports is dropped by default. Allow the Docker subnets:
   ```bash
   sudo ufw allow from 172.17.0.0/16 to any port 8001 proto tcp
   sudo ufw allow from 172.18.0.0/16 to any port 8001 proto tcp
   ```

**Troubleshooting:** `journalctl -u aicampus-llm-tunnel -n 50` —
`Permission denied (publickey)` points to a key problem, otherwise to the SSH
server/network. The connection can be tested at any time in the admin
console (LLM configuration → test).

## 6. Backups & data locations

| Data | Location |
|---|---|
| Database, uploads, media, task files, submissions, sleep backups | `<repo>/data/` (volume) |
| Workspace assets (data, tests, task scripts) | `<repo>/data/compute-assets/` on each agent host (bind mount — the Docker daemon needs host paths) |
| Task images (`.init.sh` builds) | Docker images on the host of each agent |
| Student volumes | Docker volumes `aicampus-ws-*` on the host of each agent |

### 6.1 Automatic backups (restic)

Daily via cron, `deploy/aicampus-backup.sh` backs up `data/` and `.env` as
encrypted snapshots into a [restic](https://restic.net/) repository. The live
database is first copied **online-consistently** to
`data/.backup_staging/aicampus-consistent.db` — the app keeps running; the
live DB files themselves are excluded from the snapshot. After a successful
run the script writes a success marker; the admin console warns if backups
are missing or stale, and the automatic trash purge only runs after a
successful backup.

**Retention:** 14 daily + 4 weekly ≈ 35 days.

> The script contains hard-coded paths (restic binary, lock file, `PATH`) of
> the reference installation — adjust them before use.

#### Setup (once)

```bash
# 1. Install restic (static binary from the GitHub releases or package manager)

# 2. Create the repository
mkdir -p ~/backups/aicampus/repo
export RESTIC_REPOSITORY=~/backups/aicampus/repo
export RESTIC_PASSWORD=$(openssl rand -hex 24)
restic init
```

3. Put both values into `.env`:

```ini
BACKUP_REPO=/home/<user>/backups/aicampus/repo
BACKUP_PASSWORD=<hex password>
```

4. Add a cron entry (`crontab -e`):

```cron
0 3 * * * /path/to/AICampus/deploy/aicampus-backup.sh >> /home/<user>/backups/aicampus/backup.log 2>&1
```

> **Caution:** whoever loses the repository password loses the backup. Keep a
> copy outside the server (`.env` itself is inside the backup).

#### Operation

| Task | Command |
|---|---|
| Check the log | `tail -50 ~/backups/aicampus/backup.log` |
| List snapshots | `restic snapshots` (with `RESTIC_REPOSITORY`/`RESTIC_PASSWORD` from `.env`) |
| Check integrity | `restic check --read-data-subset=5%` |
| Restore drill | `scripts/verify_backup.sh` (restores the latest snapshot into a temp directory, runs `PRAGMA integrity_check` — overwrites nothing) |

#### Restore

```bash
export RESTIC_REPOSITORY=<BACKUP_REPO from .env>
export RESTIC_PASSWORD=<BACKUP_PASSWORD from .env>
restic snapshots                      # choose a snapshot
restic restore <snapshot-id> --target /tmp/aicampus-restore
```

The target contains `data/` and `.env`. Then: stop the app, replace or merge
`data/`, put `data/.backup_staging/aicampus-consistent.db` in place as
`data/aicampus.db` (delete WAL/SHM files), check `.env`, start the app.

**GDPR:** after an erasure request (Art. 17), older snapshots must **not** be
restored, nor individual records concerning the deleted person extracted from
them. The short retention (~35 days) plus this rule keeps the backup
compliant.

#### Compute agents

Docker volumes (`aicampus-ws-*`) and task images on the compute hosts are
**not** covered by this backup. With sleep backups enabled (`AICAMPUS_URL`),
idle workspaces are moved to `data/workspace_backups/` and are covered;
submitted solutions are always stored in `data/submissions/`.

## 7. Security (summary)

- The agent binds only to `127.0.0.1` or the Compose network. The only
  external access path is an SSH tunnel with key auth.
- Every AICampus → agent request carries an HMAC operation token (60 s,
  scoped to workspace/task). Empty key = open (development only!).
- Workspace containers: `--network=none` by default (internet is opt-in per
  task), CPU/RAM/PID limits, disk quota watchdog, only `/workspace`
  persistent. The root FS is writable but ephemeral (image entrypoints such
  as the s6 init of desktop images need it; its size is watched, grading
  runs in a fresh container).
- Network guard: all container networks use `aic-*` bridges; the agent
  installs host firewall rules (position 1 of FORWARD/INPUT) so containers
  reach the internet and the host only on 80/443 — never private ranges,
  the tailnet or host ports such as SSH/LLM tunnels. Status: engine badge.
  AI chat containers (`aicc-*`) reach only AICampus itself on 443 — no
  internet, no DNS.
- Private files (`.solution/`, private tests) live only on the AICampus disk
  and are injected into a fresh container only for grading — never into the
  student volume.
- Media/avatars are served directly by nginx in production (section 3);
  privacy comes from the unguessable UUID file names.
- **In production:** set `SECRET_KEY`, change the admin password,
  `DEBUG=false` (also hides the API docs), nginx with TLS in front
  (section 3), configure backups (section 6).
