#!/usr/bin/env sh
# Builds the relay binary natively (for a natively running agent;
# in the compose setup compute_agent/Dockerfile builds the binary
# selbst in einer Multi-Stage-Build-Stufe).
#
# Voraussetzungen: Go-Toolchain (>= 1.21).
# Result: compute_agent/relay/relay (static, CGO off).
set -e
cd "$(dirname "$0")/../compute_agent/relay"
CGO_ENABLED=0 go build -ldflags="-s -w" -o relay .
echo "Bereit: $(pwd)/relay"
