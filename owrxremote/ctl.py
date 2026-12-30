# SPDX-License-Identifier: GPL-3.0-or-later
"""Stdlib-only API client and `ctl` CLI for OpenWebRX+ Desktop Client."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class ApiClient:
    """Minimal stdlib-only HTTP/JSON client for `/api/v1`."""

    def __init__(self, base_url: str = "http://127.0.0.1:7373", token: str = "", timeout: float = 65.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/api/v1{path}"
        if params:
            clean_q = {k: v for k, v in params.items() if v is not None}
            if clean_q:
                url = f"{url}?{urlencode(clean_q)}"
        data = None
        if method == "POST":
            data = json.dumps(body or {}).encode("utf-8")
        req = Request(url, data=data, headers=self._headers(json_body=(method == "POST")), method=method)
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

    def _request_bytes(self, path: str, params: dict[str, Any] | None = None) -> bytes:
        url = f"{self.base_url}/api/v1{path}"
        if params:
            clean_q = {k: v for k, v in params.items() if v is not None}
            if clean_q:
                url = f"{url}?{urlencode(clean_q)}"
        req = Request(url, headers=self._headers(), method="GET")
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except HTTPError as e:
            try:
                raw = e.read().decode("utf-8", errors="replace")
            finally:
                e.close()
            raise RuntimeError(f"HTTP {e.code}: {raw}") from e
        except URLError as e:
            raise RuntimeError(f"cannot reach API at {self.base_url}: {e.reason}") from e

    def info(self) -> dict[str, Any]:
        return self._request("GET", "")

    def status(self, *, compact: bool = False) -> dict[str, Any]:
        return self._request("GET", "/status", params={"compact": "true"} if compact else None)

    def profiles(self) -> dict[str, Any]:
        return self._request("GET", "/profiles")

    def select_profile(self, profile_id: str, *, wait: float = 0.0) -> dict[str, Any]:
        body: dict[str, Any] = {"profile_id": profile_id}
        if wait:
            body["wait"] = wait
        return self._request("POST", "/profiles", body)

    def bookmarks(self) -> dict[str, Any]:
        return self._request("GET", "/bookmarks")

    def connect(
        self,
        server: str,
        *,
        magic_key: str = "",
        password: str = "",
        tls: bool = False,
        wait: float = 0.0,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"server": server, "tls": tls, "wait": wait}
        if magic_key:
            body["magic_key"] = magic_key
        elif password:
            body["password"] = password
        return self._request("POST", "/connect", body)

    def disconnect(self) -> dict[str, Any]:
        return self._request("POST", "/disconnect")

    def tune(self, **kwargs: Any) -> dict[str, Any]:
        clean = {k: v for k, v in kwargs.items() if v is not None}
        return self._request("POST", "/tune", clean)

    def dsp(self, **kwargs: Any) -> dict[str, Any]:
        clean = {k: v for k, v in kwargs.items() if v is not None}
        if not clean:
            return self._request("GET", "/dsp")
        return self._request("POST", "/dsp", clean)

    def audio(self, *, mute: bool) -> dict[str, Any]:
        return self._request("POST", "/audio", {"mute": bool(mute)})

    def audio_clip(
        self,
        *,
        seconds: float = 10.0,
        source: str = "recent",
        raw: bool = False,
        rate: int = 48000,
    ) -> bytes:
        return self._request_bytes(
            "/audio/clip",
            {
                "seconds": seconds,
                "source": source,
                "raw": "true" if raw else "false",
                "rate": rate,
            },
        )

    def record_start(self, **kwargs: Any) -> dict[str, Any]:
        clean = {k: v for k, v in kwargs.items() if v is not None}
        return self._request("POST", "/record/start", clean)

    def record_stop(self) -> dict[str, Any]:
        return self._request("POST", "/record/stop")

    # Digital Voice
    def dv(self) -> dict[str, Any]:
        return self._request("GET", "/dv")

    def dv_log(
        self,
        *,
        protocol: str | None = None,
        since: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        return self._request("GET", "/dv/log", params={"protocol": protocol, "since": since, "limit": limit})

    def dv_clear(self) -> dict[str, Any]:
        return self._request("POST", "/dv/clear")

    # Decoders & packets
    def decoders(self) -> dict[str, Any]:
        return self._request("GET", "/decoders")

    def decoder_start(
        self,
        decoder: str,
        *,
        freq_hz: float | None = None,
        freq_khz: float | None = None,
        mesh_channels: list[str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"decoder": decoder}
        if freq_hz is not None:
            body["freq_hz"] = freq_hz
        if freq_khz is not None:
            body["freq_khz"] = freq_khz
        if mesh_channels is not None:
            body["mesh_channels"] = mesh_channels
        return self._request("POST", "/decoders/start", body)

    def decoder_stop(self) -> dict[str, Any]:
        return self._request("POST", "/decoders/stop")

    def meshcore_channels(self, channels: list[str]) -> dict[str, Any]:
        return self._request("POST", "/decoders/meshcore/channels", {"channels": channels})

    def packets(
        self,
        *,
        mode: str | None = None,
        since: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        return self._request("GET", "/packets", params={"mode": mode, "since": since, "limit": limit})

    def packet_log(
        self,
        *,
        mode: str | None = None,
        since: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        return self.packets(mode=mode, since=since, limit=limit)

    def packets_clear(self, *, mode: str | None = None) -> dict[str, Any]:
        return self._request("POST", "/packets/clear", {"mode": mode} if mode else {})

    def aprs(self, *, since: int | None = None, limit: int | None = None) -> dict[str, Any]:
        return self._request("GET", "/decoders/aprs", params={"since": since, "limit": limit})

    def acars(self, *, since: int | None = None, limit: int | None = None) -> dict[str, Any]:
        return self._request("GET", "/decoders/acars", params={"since": since, "limit": limit})

    def vdl2(self, *, since: int | None = None, limit: int | None = None) -> dict[str, Any]:
        return self._request("GET", "/decoders/vdl2", params={"since": since, "limit": limit})

    def meshtastic(self, *, since: int | None = None, limit: int | None = None) -> dict[str, Any]:
        return self._request("GET", "/decoders/meshtastic", params={"since": since, "limit": limit})

    def meshcore(self, *, since: int | None = None, limit: int | None = None) -> dict[str, Any]:
        return self._request("GET", "/decoders/meshcore", params={"since": since, "limit": limit})


def _add_paging_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--since", type=int, default=None, help="Only entries with seq > since")
    parser.add_argument("--limit", type=int, default=None, help="Maximum entries to return")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="owrxremote ctl", description="Control a running OpenWebRX+ Remote instance")
    p.add_argument("--url", default="http://127.0.0.1:7373", help="API base URL")
    p.add_argument("--host", default=None, help="API host (alternative to --url)")
    p.add_argument("--port", type=int, default=7373, help="API port (used with --host)")
    p.add_argument(
        "--token",
        default=os.environ.get("OWRXREMOTE_API_TOKEN", ""),
        help="Optional API token (or set $OWRXREMOTE_API_TOKEN)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("info")
    pst = sub.add_parser("status")
    pst.add_argument("--compact", action="store_true", help="Omit full profiles and modes lists")
    sub.add_parser("profiles")
    sub.add_parser("bookmarks")

    pc = sub.add_parser("connect")
    pc.add_argument("server")
    pc.add_argument("--key", "--password", dest="key", default="", help="Optional OpenWebRX+ magic_key")
    pc.add_argument("--tls", action="store_true")
    pc.add_argument("--wait", type=float, default=0.0)

    sub.add_parser("disconnect")

    pp = sub.add_parser("profile")
    pp.add_argument("profile_id", help="Profile ID or name")
    pp.add_argument("--wait", type=float, default=0.0, help="Seconds (0-30) to wait for profile switch")

    pt = sub.add_parser("tune")
    pt.add_argument("--hz", type=float, default=None)
    pt.add_argument("--khz", type=float, default=None)
    pt.add_argument("--mhz", type=float, default=None)
    pt.add_argument("--mode", default=None)
    pt.add_argument("--passband", type=int, default=None)
    pt.add_argument("--squelch", type=float, default=None)
    pt.add_argument("--profile", default=None)
    pt.add_argument("--dmr-filter", type=int, default=None, help="DMR timeslot mask: 1=TS1, 2=TS2, 3=both")
    pt.add_argument("--hd-program", type=int, default=None, help="HD Radio audio_service_id (0=HD1, 1=HD2, ...)")
    pt.add_argument("--secondary", default=None, help="Message decoder: aprs/packet, acars, vdl2, meshtastic, meshcore, or ''")

    pdsp = sub.add_parser("dsp")
    pdsp.add_argument("--nr", choices=("on", "off"), default=None)
    pdsp.add_argument("--nr-threshold", type=int, default=None)
    pdsp.add_argument("--bandpass", choices=("on", "off"), default=None)
    pdsp.add_argument("--bandpass-center", type=float, default=None)
    pdsp.add_argument("--bandpass-width", type=float, default=None)
    pdsp.add_argument("--notch", choices=("on", "off"), default=None)
    pdsp.add_argument("--notch-center", type=float, default=None)
    pdsp.add_argument("--notch-width", type=float, default=None)

    paudio = sub.add_parser("audio")
    g_mute = paudio.add_mutually_exclusive_group(required=True)
    g_mute.add_argument("--mute", action="store_true")
    g_mute.add_argument("--unmute", action="store_true")

    pclip = sub.add_parser("audio-clip")
    pclip.add_argument("--seconds", type=float, default=10.0)
    pclip.add_argument("--source", choices=("recent", "live"), default="recent")
    pclip.add_argument("--raw", action="store_true")
    pclip.add_argument("--rate", type=int, choices=(8000, 16000, 24000, 48000), default=48000)
    pclip.add_argument("--out", required=True, help="Output .wav path")

    pr = sub.add_parser("record-start")
    pr.add_argument("--path", default=None)
    pr.add_argument("--dir", dest="directory", default=None)
    pr.add_argument("--name", default=None)
    pr.add_argument("--max-seconds", type=float, default=None)
    sub.add_parser("record-stop")

    sub.add_parser("dv")
    pdvl = sub.add_parser("dv-log")
    pdvl.add_argument("--protocol", default=None)
    _add_paging_args(pdvl)
    sub.add_parser("dv-clear")

    sub.add_parser("decoders")
    pds = sub.add_parser("decoder-start")
    pds.add_argument("decoder", choices=("aprs", "packet", "acars", "vdl2", "meshtastic", "meshcore"))
    pds.add_argument("--hz", type=float, default=None)
    pds.add_argument("--khz", type=float, default=None)
    pds.add_argument("--mhz", type=float, default=None)
    pds.add_argument("--channel", action="append", default=None, help="MeshCore hashtag channel (repeatable)")
    sub.add_parser("decoder-stop")

    pmc = sub.add_parser("meshcore-channels")
    pmc.add_argument("channels", nargs="+", help="Hashtag channel names (e.g. #test #mesh)")

    for name in ("packets", "packet-log"):
        ppk = sub.add_parser(name)
        ppk.add_argument("--mode", default=None)
        _add_paging_args(ppk)

    ppkc = sub.add_parser("packets-clear")
    ppkc.add_argument("--mode", default=None)

    for dec_cmd in ("aprs", "acars", "vdl2", "meshtastic", "meshcore"):
        _add_paging_args(sub.add_parser(dec_cmd))

    args = p.parse_args(argv)
    base_url = f"http://{args.host}:{args.port}" if args.host else args.url
    client = ApiClient(base_url=base_url, token=args.token)
    try:
        if args.cmd == "info":
            res = client.info()
        elif args.cmd == "status":
            res = client.status(compact=args.compact)
        elif args.cmd == "profiles":
            res = client.profiles()
        elif args.cmd == "bookmarks":
            res = client.bookmarks()
        elif args.cmd == "connect":
            res = client.connect(args.server, magic_key=args.key, tls=args.tls, wait=args.wait)
        elif args.cmd == "disconnect":
            res = client.disconnect()
        elif args.cmd == "profile":
            res = client.select_profile(args.profile_id, wait=args.wait)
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
                audio_service_id=args.hd_program,
                secondary_mod=args.secondary,
            )
        elif args.cmd == "dsp":
            res = client.dsp(
                nr=(None if args.nr is None else args.nr == "on"),
                nr_threshold=args.nr_threshold,
                bandpass_enabled=(None if args.bandpass is None else args.bandpass == "on"),
                bandpass_center=args.bandpass_center,
                bandpass_width=args.bandpass_width,
                notch_enabled=(None if args.notch is None else args.notch == "on"),
                notch_center=args.notch_center,
                notch_width=args.notch_width,
            )
        elif args.cmd == "audio":
            res = client.audio(mute=bool(args.mute))
        elif args.cmd == "audio-clip":
            wav_bytes = client.audio_clip(
                seconds=args.seconds,
                source=args.source,
                raw=args.raw,
                rate=args.rate,
            )
            with open(args.out, "wb") as f:
                f.write(wav_bytes)
            print(json.dumps({"ok": True, "path": args.out, "bytes": len(wav_bytes)}, indent=2))
            return 0
        elif args.cmd == "record-start":
            res = client.record_start(
                path=args.path,
                dir=args.directory,
                name=args.name,
                max_seconds=args.max_seconds,
            )
        elif args.cmd == "record-stop":
            res = client.record_stop()
        elif args.cmd == "dv":
            res = client.dv()
        elif args.cmd == "dv-log":
            res = client.dv_log(protocol=args.protocol, since=args.since, limit=args.limit)
        elif args.cmd == "dv-clear":
            res = client.dv_clear()
        elif args.cmd == "decoders":
            res = client.decoders()
        elif args.cmd == "decoder-start":
            hz = args.hz
            if args.mhz is not None:
                hz = args.mhz * 1_000_000.0
            res = client.decoder_start(
                args.decoder,
                freq_hz=hz,
                freq_khz=args.khz,
                mesh_channels=args.channel,
            )
        elif args.cmd == "decoder-stop":
            res = client.decoder_stop()
        elif args.cmd == "meshcore-channels":
            res = client.meshcore_channels(args.channels)
        elif args.cmd in ("packets", "packet-log"):
            res = client.packets(mode=args.mode, since=args.since, limit=args.limit)
        elif args.cmd == "packets-clear":
            res = client.packets_clear(mode=args.mode)
        elif args.cmd == "aprs":
            res = client.aprs(since=args.since, limit=args.limit)
        elif args.cmd == "acars":
            res = client.acars(since=args.since, limit=args.limit)
        elif args.cmd == "vdl2":
            res = client.vdl2(since=args.since, limit=args.limit)
        elif args.cmd == "meshtastic":
            res = client.meshtastic(since=args.since, limit=args.limit)
        elif args.cmd == "meshcore":
            res = client.meshcore(since=args.since, limit=args.limit)
        else:
            return 2
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 2

    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1
