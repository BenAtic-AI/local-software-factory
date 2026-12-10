"""Serve the real built application with disposable browser-test data.

No user repositories, login state, or model services are used. Stop the server
normally so its temporary project directory is removed after the tests.
"""

from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path

import uvicorn

from local_factory.web import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8082)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    password = os.environ.get("FACTORY_E2E_PASSWORD", "factory-browser-test-password")
    with tempfile.TemporaryDirectory(prefix="factory-browser-") as directory:
        app = create_app(Path(directory), password=password)
        try:
            uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
        finally:
            app.state.executor.shutdown(wait=True)


if __name__ == "__main__":
    main()
