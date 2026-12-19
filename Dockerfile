# AICampus web app (FastAPI)
#
# Build:  docker build -t aicampus-app .
# Run:    see deploy/compose.local.yml (local) or deploy/README.md
#
# The app expects its runtime data (DB, uploads, workspaces,
# submissions) in the directory /app/data — please mount it as a volume,
# otherwise the data is lost along with the container.

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first (build cache)
# libcairo2: system library for cairosvg (SVG rasterization during import)
COPY requirements.txt .
RUN apt-get update \
    && apt-get install -y --no-install-recommends libcairo2 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt

# Code
COPY . .

# Runtime data (DB, uploads, …) — overlay via volume
RUN mkdir -p /app/data

EXPOSE 8000

# timeout-graceful-shutdown: on reload/restart, open SSE streams
# (bell livestream) must not block the shutdown forever — after 5 s
# remaining connections are closed forcibly, clients reconnect.
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "5"]
