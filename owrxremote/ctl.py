# SPDX-License-Identifier: GPL-3.0-or-later
"""Stdlib-only API client and `ctl` CLI for OpenWebRX+ Desktop Client."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class ApiClient:
    """Minimal stdlib-only HTTP/JSON client for `/api/v1`."""

    def __init__(self, base_url: str = "http://127.0.0.1:7373", token: str = "", timeout: float = 65.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}/api/v1{path}"
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            data = json.dumps(body or {}).encode("utf-8")
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            try:
                raw = e.read().decode("utf-8", errors="replace")
            finally:
                e.close()
            try:
                return json.loads(raw)
            except Exception:
                raise RuntimeError(f"HTTP {e.code}: {raw}") from e
        except URLError as e:
            raise RuntimeError(f"cannot reach API at {self.base_url}: {e.reason}") from e

    def status(self) -> dict[str, Any]:
        return self._request("GET", "/status")

    def profiles(self) -> dict[str, Any]:
        return self._request("GET", "/profiles")

    def dv_log(self) -> dict[str, Any]:
        return self._request("GET", "/dv/log")

    def packet_log(self) -> dict[str, Any]:
        return self._request("GET", "/packet/log")

    def connect(self, server: str, *, magic_key: str = "", tls: bool = False, wait: float = 0.0) -> dict[str, Any]:
        return self._request("POST", "/connect", {"server": server, "magic_key": magic_key, "tls": tls, "wait": wait})

    def disconnect(self) -> dict[str, Any]:
        return self._request("POST", "/disconnect")

    def select_profile(self, profile_id: str) -> dict[str, Any]:
        return self._request("POST", "/profile/select", {"profile_id": profile_id})

    def tune(self, **kwargs: Any) -> dict[str, Any]:
        clean = {k: v for k, v in kwargs.items() if v is not None}
        return self._request("POST", "/tune", clean)

    def record_start(self, **kwargs: Any) -> dict[str, Any]:
        clean = {k: v for k, v in kwargs.items() if v is not None}
        return self._request("POST", "/record/start", clean)

    def record_stop(self) -> dict[str, Any]:
        return self._request("POST", "/record/stop")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="owrxremote ctl", description="Control a running OpenWebRX+ Remote instance")
    p.add_argument("--url", default="http://127.0.0.1:7373", help="API base URL")
    p.add_argument("--token", default="", help="Optional bearer token")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    sub.add_parser("profiles")
    sub.add_parser("dv-log")
    sub.add_parser("packet-log")

    pc = sub.add_parser("connect")
    pc.add_argument("server")
    pc.add_argument("--key", default="", help="Optional OpenWebRX+ magic_key")
    pc.add_argument("--tls", action="store_true")
    pc.add_argument("--wait", type=float, default=0.0)

    sub.add_parser("disconnect")

    pp = sub.add_parser("profile")
    pp.add_argument("profile_id")

    pt = sub.add_parser("tune")
    pt.add_argument("--hz", type=float, default=None)
    pt.add_argument("--khz", type=float, default=None)
    pt.add_argument("--mhz", type=float, default=None)
    pt.add_argument("--mode", default=None)
    pt.add_argument("--passband", type=int, default=None)
    pt.add_argument("--squelch", type=float, default=None)
    pt.add_argument("--profile", default=None)
    pt.add_argument("--dmr-filter", type=int, default=None, help="DMR timeslot mask: 1=TS1, 2=TS2, 3=both")
    pt.add_argument("--secondary", default=None, help="Message decoder: packet (APRS), acars, vdl2, meshtastic, meshcore, or '' to stop")

    pr = sub.add_parser("record-start")
    pr.add_argument("--path", default=None)
    pr.add_argument("--dir", dest="directory", default=None)
    pr.add_argument("--name", default=None)
    pr.add_argument("--max-seconds", type=float, default=None)

    sub.add_parser("record-stop")

    args = p.parse_args(argv)
    client = ApiClient(base_url=args.url, token=args.token)
    try:
        if args.cmd == "status":
            res = client.status()
        elif args.cmd == "profiles":
            res = client.profiles()
        elif args.cmd == "dv-log":
            res = client.dv_log()
        elif args.cmd == "packet-log":
            res = client.packet_log()
        elif args.cmd == "connect":
            res = client.connect(args.server, magic_key=args.key, tls=args.tls, wait=args.wait)
        elif args.cmd == "disconnect":
            res = client.disconnect()
        elif args.cmd == "profile":
            res = client.select_profile(args.profile_id)
        elif args.cmd == "tune":
            hz = args.hz
            if args.mhz is not None:
                hz = args.mhz * 1_000_000.0
            res = client.tune(
                freq_hz=hz,
                freq_khz=args.khz,
                mode=args.mode,
                passband=args.passband,
                squelch_level=args.squelch,
                profile_id=args.profile,
                dmr_filter=args.dmr_filter,
                secondary_mod=args.secondary,
            )
        elif args.cmd == "record-start":
            res = client.record_start(
                path=args.path,
                dir=args.directory,
                name=args.name,
                max_seconds=args.max_seconds,
            )
        elif args.cmd == "record-stop":
            res = client.record_stop()
        else:
            return 2
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 1

    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1
