"""Local HTTP server and its platform-specific event loop."""
from __future__ import annotations

import asyncio
import sys

import uvicorn


def run_server(application, port: int) -> None:
    options = dict(host="127.0.0.1", port=port, log_level="warning")
    if sys.platform != "win32":
        uvicorn.run(application, **options)
        return

    # Python 3.12's Proactor transport can raise WinError 10054 from
    # _call_connection_lost when the browser cancels a media request.
    # Use a selector only for this HTTP loop, without changing the process-wide
    # policy: OCR uses its own loop, and FFmpeg runs via synchronous subprocess.
    # Drive serve() ourselves: Server.run() may choose Proactor again.
    server = uvicorn.Server(uvicorn.Config(application, **options))
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(server.serve())
