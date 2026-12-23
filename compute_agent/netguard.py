"""
Host firewall for all AICampus container networks (bridge interfaces `aic-*`,
see docker_ops.ensure_network).

Rule: internet yes, AICampus via HTTP(S) yes, internal network no.
- FORWARD (→ AICAMPUS-FWD, at position 1): containers must not reach
  private/internal ranges (LAN, tailnet, link-local, …). DNS (53) stays
  allowed so name resolution keeps working with internal resolvers.
- INPUT (→ AICAMPUS-IN, at position 1): from the host itself only tcp 80/443 (AICampus,
  nginx) — no SSH, no tunnels (LLM, agent ports).
Locked networks (`aicc-*`, spec "only_host", AI chat): ONLY tcp 443 to that
host, nothing else — no internet, no DNS.
Containers with `--network none` have no network at all anyway.

The agent applies the rules itself on startup (and re-checks them
periodically) via a short-lived helper container with `--net=host` +
NET_ADMIN from its own image (iptables is installed there) — so every
engine host is protected automatically, also after a reboot. Idempotent:
own chains are replaced atomically, jumps are inserted only once.
"""

import logging
import os
import socket
import subprocess
import threading

from . import config, docker_ops

logger = logging.getLogger(__name__)

STATUS: dict = {"state": "pending", "error": ""}
_LOCK = threading.Lock()
_REJECT = "REJECT --reject-with icmp-admin-prohibited"
# Targets of locked containers (aicc-*, spec "only_host"). In memory only: after
# an agent restart they are blocked until the next ensure_container.
ALLOWED_IPS: set[str] = set()


def _script(check_only: bool) -> str:
    """Shell script for the helper container (iptables, nft backend of the
    image = backend of the host on current distros).

    The jumps sit at POSITION 1 of FORWARD/INPUT (not in DOCKER-USER):
    other chains before DOCKER-USER (e.g. tailscale's ts-forward) would
    otherwise ACCEPT the traffic first. check_only: exit early if both
    jumps are still at the top (re-check after tailscale/docker restarts)."""
    allowed = sorted(ALLOWED_IPS)
    fwd = [
        *(f"-i aicc-+ -d {ip} -p tcp --dport 443 -j RETURN" for ip in allowed),
        f"-i aicc-+ -j {_REJECT}",
        "-p udp --dport 53 -j RETURN",
        "-p tcp --dport 53 -j RETURN",
        *(f"-d {c} -j {_REJECT}" for c in config.NET_BLOCK_CIDRS),
    ]
    inp = [
        *(f"-i aicc-+ -d {ip} -p tcp --dport 443 -j RETURN" for ip in allowed),
        f"-i aicc-+ -j {_REJECT}",
        "-m conntrack --ctstate ESTABLISHED,RELATED -j RETURN",
        "-p tcp -m multiport --dports 80,443 -j RETURN",
        "-p udp --dport 53 -j RETURN",
        "-p tcp --dport 53 -j RETURN",
        f"-j {_REJECT}",
    ]
    rules = "\n".join([f"-A AICAMPUS-FWD {r}" for r in fwd] + [f"-A AICAMPUS-IN {r}" for r in inp])
    head = """top() { [ "$(iptables -S "$1" | sed -n 2p)" = "-A $1 -i aic+ -j $2" ]; }
"""
    check = ("top FORWARD AICAMPUS-FWD && top INPUT AICAMPUS-IN "
             "&& [ \"$(iptables -S AICAMPUS-FWD | wc -l)\" -gt 2 ] && exit 0\n")
    return head + (check if check_only else "") + f"""set -e
iptables-restore --noflush <<'RULES'
*filter
:AICAMPUS-FWD - [0:0]
:AICAMPUS-IN - [0:0]
{rules}
COMMIT
RULES
iptables -D DOCKER-USER -i aic+ -j AICAMPUS-FWD 2>/dev/null || true
for pair in FORWARD:AICAMPUS-FWD INPUT:AICAMPUS-IN; do
  ch=${{pair%%:*}}; tg=${{pair#*:}}
  if ! top "$ch" "$tg"; then
    while iptables -D "$ch" -i aic+ -j "$tg" 2>/dev/null; do :; done
    iptables -I "$ch" 1 -i aic+ -j "$tg"
  fi
done
"""


def _own_image() -> str | None:
    """Image of the agent container itself (None = agent runs natively)."""
    if not os.path.exists("/.dockerenv"):
        return None
    proc = docker_ops._docker("inspect", "-f", "{{.Config.Image}}",
                              socket.gethostname(), check=False, timeout=30)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode().strip() or None


def apply(check_only: bool = False) -> None:
    """Apply the rules (check_only: only if the jumps are missing)."""
    if not config.NET_GUARD:
        STATUS.update(state="disabled", error="")
        return
    with _LOCK:
        script = _script(check_only)
        image = _own_image()
        if image:
            cmd = ["docker", "run", "--rm", "--net=host",
                   "--cap-add", "NET_ADMIN", "--cap-add", "NET_RAW",
                   "--entrypoint", "sh", image, "-c", script]
        else:
            cmd = ["sh", "-c", script]  # native agent: needs root + iptables
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=120)
        except Exception as e:  # noqa: BLE001
            STATUS.update(state="error", error=str(e)[:300])
            logger.error("netguard: %s", e)
            return
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).decode(errors="replace")[-300:]
            STATUS.update(state="error", error=err.strip())
            logger.error("netguard: rules could not be applied: %s", err)
            return
        if STATUS.get("state") != "ok":
            logger.info("netguard: firewall rules for aic+ active (%s)",
                        ", ".join(config.NET_BLOCK_CIDRS))
        STATUS.update(state="ok", error="")


def allow(ip: str) -> bool:
    """Open tcp 443 to this IP for locked containers. False = firewall not active."""
    if ip not in ALLOWED_IPS or STATUS["state"] != "ok":
        ALLOWED_IPS.add(ip)
        apply()
    return STATUS["state"] == "ok"


def guard_loop(stop: threading.Event) -> None:
    """Startup: full apply; then re-check every 5 min (e.g. tailscale/
    docker/ufw restart re-inserted their chains before ours)."""
    apply()
    while not stop.wait(300):
        apply(check_only=True)
