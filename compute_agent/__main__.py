"""Entry-Point: python -m compute_agent"""

import logging

import uvicorn

from . import config

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    # API only internally — the public port HOST:PORT is served by the
    # preview front (preview.py), which passes API traffic through to here.
    uvicorn.run("compute_agent.main:app", host="127.0.0.1",
                port=config.API_INTERNAL_PORT, log_level="info")
