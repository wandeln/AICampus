# deploy/ — installation and operations files

All setups are described in detail in
[docs/installation.md](../docs/installation.md); the **quick start**
(Docker, single machine) is in the [main README](../README.md).

| File | Purpose |
|---|---|
| `compose.local.yml` | AICampus + compute agent in one Compose stack (single machine) |
| `compose.dev.yml` | Overlay: live code + auto-reload (development mode) |
| `compose.compute-only.yml` | Compute agent only (dedicated compute servers) |
| `compose.compute-only.gpu.yml` | Overlay for compute servers with NVIDIA GPUs |
| `compute-agent-update.sh` | Update a compute server: pulls and rebuilds the agent image only if `compute_agent/` changed |
| `install_compute_host.sh` | One-time setup of a compute server (Ubuntu 22.04: Docker + NVIDIA Container Toolkit) — adjust the user name before use |
| `nginx.example.conf` | nginx production template for the host (TLS, `/static`, `/media`, `/avatars` served directly, preview subdomains) |
| `aicampus-backup.sh` | Daily restic backup of `data/` and `.env` (cron) — adjust the hard-coded paths |
| `aicampus-compute-tunnel.service` | systemd unit template: SSH tunnel to a remote compute server |
| `aicampus-llm-tunnel.service` | systemd unit: SSH tunnel to an LLM server (see installation.md §5) |

The remaining `*.service` files (`aicampus-compute-tunnel.<host>.service`,
`aicampus-llm-tunnel.<host>.service`) are site-specific variants of the two
tunnel units for the hosts of the reference installation; use them as
examples.

## Temporary security measures (to be removed again!)

| Since | Measure | Hosts | Remove when … |
|---|---|---|---|
| 2026-12-17 | **Dirty Wrap (CVE-2026-145930):** kernel module `tls` blocked via `/etc/modprobe.d/dirtywrap.conf` (`install tls /bin/false`) | hochficht (web server), venusberg, yongsongpeak | … the **running** kernel is fixed according to <https://ubuntu.com/security/CVE-2026-145930> (check `uname -r` after update + reboot). Then: `sudo rm /etc/modprobe.d/dirtywrap.conf` |

While the block is active, TLS (nginx, stunnel, vLLM containers) runs purely
in user space — no loss of functionality. Check: `lsmod | grep -w tls` must be
empty. Block new compute hosts as well until the kernel fix is available
(they run student code in containers).
