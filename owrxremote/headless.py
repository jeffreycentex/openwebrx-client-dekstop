# SPDX-License-Identifier: GPL-3.0-or-later
"""Headless entry point (--headless). Must never import PySide6."""

from __future__ import annotations

import argparse
import logging
import signal
import threading

from .api import ApiServer
from .rigctld import RigctldServer
from .service import OwrxService, default_record_dir

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="owrxremote --headless", description="Run OpenWebRX+ Remote without a GUI")
    p.add_argument("--api-host", default="127.0.0.1")
    p.add_argument("--api-port", type=int, default=7373)
    p.add_argument("--api-token", default="")
    p.add_argument("--rigctld-host", default="127.0.0.1")
    p.add_argument("--rigctld-port", type=int, default=4532)
    p.add_argument("--no-rigctld", action="store_true")
    p.add_argument("--record-dir", default=default_record_dir())
    p.add_argument("--server", default="", help="Optional OpenWebRX+ server to connect on startup")
    p.add_argument("--key", default="", help="Optional OpenWebRX+ magic_key")
    p.add_argument("--debug", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    service = OwrxService(record_dir=args.record_dir)
    api = ApiServer(service, host=args.api_host, port=args.api_port, token=args.api_token)
    rig = None if args.no_rigctld else RigctldServer(service, host=args.rigctld_host, port=args.rigctld_port)

    stop = threading.Event()

    def _sig(*_):
        stop.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    try:
        api.start()
        if rig is not None:
            rig.start()
        if args.server:
            service.connect(args.server, magic_key=args.key)
        while not stop.wait(0.5):
            pass
    finally:
        if rig is not None:
            rig.stop()
        api.stop()
        service.close()
    return 0
