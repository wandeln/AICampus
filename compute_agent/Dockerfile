# Compute-Agent (FastAPI + docker-CLI)
#
# The agent talks to the host's Docker daemon via docker.sock.
# Security: do not publish host ports (except 127.0.0.1 for hybrid
# operation), no empty AGENT_KEY in production.

# Compile relay source first (Go stage) — the static binary
# (~1–2 MB) ends up in the agent image and is copied on demand via `docker cp`
# into the workspace containers (preview tunnel).
FROM golang:1.24-alpine AS relay
WORKDIR /build
COPY compute_agent/relay/go.mod compute_agent/relay/relay.go .
RUN CGO_ENABLED=0 go build -ldflags="-s -w" -o /out/relay .

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    # Inside the container: bind 0.0.0.0 (reachable only via the
    # compose network / host-bound port — see deploy/README.md)
    AGENT_HOST=0.0.0.0

# docker-CLI (talks to the host daemon via socket); iptables for the
# network guard helper container (netguard.py, runs this image with --net=host)
RUN apt-get update \
    && apt-get install -y --no-install-recommends docker-cli ca-certificates iptables \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY compute_agent/requirements.txt requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY compute_agent/ compute_agent/
COPY --from=relay /out/relay compute_agent/relay/relay

EXPOSE 8700
CMD ["python", "-m", "compute_agent"]
