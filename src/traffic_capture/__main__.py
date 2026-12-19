"""Entry point for the traffic-capture recorder (`python -m traffic_capture`).

Starts the recorder thread (MJPEG pull → H.264 segments + JPEG stills under
CAPTURE_OUTPUT_DIR) and the minimal HTTP surface on --port (/healthz, /status,
/latest.jpg).
"""

from __future__ import annotations

import argparse
import logging
import os
import signal

from .config import Config
from .recorder import Recorder
from .server import make_server

DEFAULT_PORT = int(os.environ.get("PORT", 8860))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="traffic_capture",
        description="Highway traffic recorder (MJPEG → H.264 segments + stills).",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="streamable-http",
        help="Accepted for compatibility with the generated CMD; ignored.",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Bind address for the HTTP server (default: 0.0.0.0).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Port for the HTTP server (default: {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("CAPTURE_LOG_LEVEL", "INFO"),
        help="Log level (default: INFO).",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config.from_env()
    recorder = Recorder(config)
    try:
        recorder.start()
    except OSError as exc:
        logging.error("recorder failed to start: %s", exc)
        return 1
    server = make_server(args.host, args.port, recorder)
    logging.info(
        "traffic-capture listening on http://%s:%d (source=%s output=%s)",
        args.host,
        args.port,
        config.source_url,
        config.output_dir,
    )

    def _shutdown(signum, _frame):
        logging.info("signal %s received, shutting down", signum)
        recorder.stop_event.set()
        # serve_forever runs on this thread; raise SystemExit via shutdown call.
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        recorder.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
