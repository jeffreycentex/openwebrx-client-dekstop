# SPDX-License-Identifier: GPL-3.0-or-later
"""Qt-free application service (`OwrxService`).

Single entry point for connect, disconnect, profile switching, tuning,
recording, and DSP controls. The GUI, HTTP API, Hamlib rigctld, and headless
mode all drive this class so state stays synchronized everywhere.
"""

from __future__ import annotations

from collections import deque
import dataclasses
import logging
import math
import os
import re
import ssl
import threading
import time
from typing import Any, Callable

from . import __version__
from .commands import CommandQueue, command
from .dv import DvTracker, HdArtTracker
from .radio import BUSY, CONNECTED, FAILED, IDLE, RadioController
from .sinks import SoundCardSink, default_recording_name, make_file_sink
from .state import (
    DECODERS,
    MIN_FREQ_HZ,
    HdImage,
    ServerSpec,
    TuneState,
    normalize_mode,
)

log = logging.getLogger(__name__)

TICK_SECONDS = 0.5
PACKET_LOG_LIMIT = 500
_SAFE = re.compile(r"[^A-Za-z0-9._+-]+")


def _safe(text: str) -> str:
    return _SAFE.sub("_", str(text)).strip("._") or "x"


def default_record_dir() -> str:
    return os.path.join(os.path.expanduser("~"), "Music", "OpenWebRX")


class ApiError(Exception):
    """Error with a stable machine-readable code (used by the HTTP API)."""

    def __init__(self, code: str, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status


class OwrxService:
    """Single-owner Qt-free service driving RadioController and recordings."""

    def __init__(
        self,
        on_event: Callable[[str, Any], None] | None = None,
        record_dir: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        start_ticker: bool = True,
        ssl_context: ssl.SSLContext | None = None,
        min_profile_switch_s: float = 1.0,
    ) -> None:
        self._on_event = on_event or (lambda kind, payload: None)
        self.record_dir = record_dir or default_record_dir()
        self._clock = clock
        self._lock = threading.RLock()
        self._commands = CommandQueue()

        self._rec_deadline: float | None = None
        self._rec_max: float | None = None
        self._state_cv = threading.Condition()
        self.dv = DvTracker()
        self._packets: deque = deque(maxlen=PACKET_LOG_LIMIT)
        self.hd_art = HdArtTracker()
        self._hd_shown: HdImage | None = None
        self._hd_tuned: tuple[int, str, int] | None = None

        self.radio = RadioController(
            on_event=self._on_radio_event,
            clock=clock,
            ssl_context=ssl_context,
        )
        self.radio.min_profile_switch_s = float(min_profile_switch_s)

        self._ticker_stop = threading.Event()
        self._ticker: threading.Thread | None = None
        if start_ticker:
            self._ticker = threading.Thread(target=self._tick_loop, name="owrx-ticker", daemon=True)
            self._ticker.start()

    # ------------------------------------------------------------------
    # Event forwarding (runs on radio worker thread — never take _lock!)
    # ------------------------------------------------------------------

    def _on_radio_event(self, kind: str, payload: Any) -> None:
        if kind == "state":
            with self._state_cv:
                self._state_cv.notify_all()
            if payload[0] != CONNECTED:
                self.hd_art.clear()
        elif kind == "tune":
            tuned = (payload.freq_hz, payload.mode, payload.audio_service_id)
            if tuned != self._hd_tuned:
                self._hd_tuned = tuned
                self.hd_art.clear()
        elif kind == "hd_image":
            # One for the previous station or program may still be on its way.
            tune = self.radio.tune
            if (
                tune.mode == "HDR"
                and payload.program in (None, tune.audio_service_id)
                and (payload.freq_hz is None or abs(payload.freq_hz - tune.freq_hz) < 100_000)
            ):
                self.hd_art.add(payload)
        elif kind == "dv_metadata":
            if payload.protocol == "HDR":
                self.hd_art.song(payload.alias, payload.target)
            entry = self.dv.update(payload, self.radio.tune.freq_hz)
            if entry is not None:
                try:
                    self._on_event("dv_log_entry", entry)
                except Exception:
                    log.exception("service event callback failed for dv_log_entry")
        elif kind == "packet":
            # The receiver already drops Meshtastic's repeats.
            if payload.mode == "MeshCore" and any(payload.is_repeat(p) for p in list(self._packets)[:20]):
                return
            self._packets.appendleft(payload)
        if kind != "hd_image":
            try:
                self._on_event(kind, payload)
            except Exception:
                log.exception("service event callback failed for %s", kind)
        shown = self.hd_art.image
        if shown is not self._hd_shown:
            self._hd_shown = shown
            try:
                self._on_event("hd_art", shown)
            except Exception:
                log.exception("service event callback failed for hd_art")

    # ------------------------------------------------------------------
    # Periodic ticker (recording max_seconds enforcement)
    # ------------------------------------------------------------------

    def _tick_loop(self) -> None:
        while not self._ticker_stop.wait(TICK_SECONDS):
            try:
                self.tick()
            except Exception:
                log.exception("service tick failed")

    def tick(self) -> None:
        with self._lock:
            deadline = self._rec_deadline
        if deadline is not None and self._clock() >= deadline:
            try:
                self.record_stop()
            except Exception:
                log.exception("auto-stopping recording at max_seconds failed")

    # ------------------------------------------------------------------
    # Connection & Profile Management
    # ------------------------------------------------------------------

    def connect(
        self,
        server: str | ServerSpec,
        *,
        magic_key: str = "",
        tls: bool = False,
        wait: float = 0.0,
    ) -> dict[str, Any]:
        if isinstance(server, ServerSpec):
            spec = server
        else:
            try:
                spec = ServerSpec.parse(server, magic_key=magic_key, tls=tls)
            except (TypeError, ValueError) as e:
                raise ApiError("bad_request", str(e), 400)

        if not math.isfinite(wait) or wait < 0 or wait > 60:
            raise ApiError("bad_request", "wait must be between 0 and 60 seconds", 400)

        self._connect_cmd(spec)

        if wait > 0:
            deadline = self._clock() + wait
            with self._state_cv:
                while True:
                    st = self.radio.state
                    if st == CONNECTED:
                        break
                    if st == BUSY:
                        raise ApiError("busy", self.radio.last_error or "server busy", 503)
                    if st == FAILED:
                        raise ApiError("connect_failed", self.radio.last_error or "connection failed", 502)
                    rem = deadline - self._clock()
                    if rem <= 0:
                        raise ApiError("timeout", "timed out waiting for connection", 504)
                    self._state_cv.wait(timeout=min(0.2, rem))

        return self.status()

    @command
    def _connect_cmd(self, spec: ServerSpec) -> None:
        self.dv.clear_live()
        self.radio.connect(spec)

    @command
    def disconnect(self) -> dict[str, Any]:
        rec_stopped = self._stop_recording_inner()
        self.dv.clear_live()
        self.radio.disconnect()
        return {"recording_stopped": rec_stopped, "status": self.status()}

    @command
    def select_profile(self, profile_id: str) -> dict[str, Any]:
        if not profile_id or not isinstance(profile_id, str):
            raise ApiError("bad_request", "profile_id is required", 400)
        self.radio.select_profile(profile_id)
        return self.status()

    # ------------------------------------------------------------------
    # Tuning & DSP
    # ------------------------------------------------------------------

    @command
    def tune(
        self,
        *,
        freq_hz: float | None = None,
        freq_khz: float | None = None,
        mode: str | None = None,
        passband: int | None = None,
        low_cut: int | None = None,
        high_cut: int | None = None,
        squelch_level: float | None = None,
        profile_id: str | None = None,
        dmr_filter: int | None = None,
        audio_service_id: int | None = None,
        secondary_mod: str | None = None,
    ) -> dict[str, Any]:
        cur = self.radio.tune
        target = cur

        # Validate all fields before applying any part
        if freq_hz is not None and freq_khz is not None:
            raise ApiError("bad_request", "specify either freq_hz or freq_khz, not both", 400)
        if freq_khz is not None:
            if not isinstance(freq_khz, (int, float)) or not math.isfinite(freq_khz):
                raise ApiError("bad_request", "freq_khz must be finite", 400)
            freq_hz = float(freq_khz) * 1000.0
        if freq_hz is not None:
            if not isinstance(freq_hz, (int, float)) or not math.isfinite(freq_hz) or freq_hz < MIN_FREQ_HZ:
                raise ApiError("bad_request", "invalid frequency", 400)
            target = target.with_freq(freq_hz)
            if target.freq_hz != cur.freq_hz:
                # Another HD Radio station may not have the same programs.
                target = dataclasses.replace(target, audio_service_id=0)

        # A decoder brings its own mode and passband; choosing a mode turns it off.
        if secondary_mod is not None:
            target = target.with_decoder(str(secondary_mod).strip().lower())
        elif mode is not None:
            target = target.with_decoder("")

        if mode is not None:
            if normalize_mode(mode, allow_dv=True) is None:
                raise ApiError("bad_request", f"unsupported mode: {mode}", 400)
            try:
                target = target.with_mode(mode, low_cut=low_cut, high_cut=high_cut, passband=passband)
            except ValueError as e:
                raise ApiError("bad_request", str(e), 400)
            decoder = DECODERS.get(target.secondary_mod)
            if decoder is not None and decoder.mode != target.mode:
                target = dataclasses.replace(target, secondary_mod="")
        elif low_cut is not None or high_cut is not None or passband is not None:
            try:
                target = target.with_mode(target.mode, low_cut=low_cut, high_cut=high_cut, passband=passband)
            except ValueError as e:
                raise ApiError("bad_request", str(e), 400)

        if squelch_level is not None:
            if not isinstance(squelch_level, (int, float)) or not math.isfinite(squelch_level):
                raise ApiError("bad_request", "squelch_level must be finite", 400)
            target = target.with_squelch(squelch_level)

        if profile_id is not None:
            target = dataclasses.replace(target, profile_id=str(profile_id))

        if dmr_filter is not None:
            if not isinstance(dmr_filter, int) or not (0 <= dmr_filter <= 3):
                raise ApiError("bad_request", "dmr_filter must be 0..3", 400)
            target = dataclasses.replace(target, dmr_filter=dmr_filter)

        if audio_service_id is not None:
            if not isinstance(audio_service_id, int) or not (0 <= audio_service_id <= 15):
                raise ApiError("bad_request", "audio_service_id must be 0..15", 400)
            target = dataclasses.replace(target, audio_service_id=audio_service_id)

        applied = self.radio.set_tune(target)
        return {"tune": self._tune_dict(applied)}

    @command
    def set_server_nr(self, enabled: bool, threshold: int = 0) -> None:
        self.radio.set_server_nr(enabled, threshold)

    @command
    def set_mesh_channels(self, hashtags: list[str]) -> None:
        self.radio.set_mesh_channels(hashtags)

    @command
    def set_audio_bandpass(self, enabled: bool, center: int, width: int) -> None:
        self.radio.set_audio_bandpass(enabled, center, width)

    @command
    def set_audio_notch(self, enabled: bool, center: int, width: int) -> None:
        self.radio.set_audio_notch(enabled, center, width)

    @command
    def set_play_device(self, slot: int, device_key: str | None, gain: float = 1.0) -> None:
        if device_key is None:
            self.radio.set_play_sink(slot, None)
            return
        sink = SoundCardSink(device_key, gain=gain)
        self.radio.set_play_sink(slot, sink)

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    @command
    def record_start(
        self,
        *,
        path: str | None = None,
        directory: str | None = None,
        name: str | None = None,
        ext: str = ".wav",
        allowed_formats: tuple[str, ...] = (".wav",),
        max_seconds: float | None = None,
    ) -> dict[str, Any]:
        if self.radio.recording_status()["active"]:
            raise ApiError("conflict", "recording is already running", 409)

        if max_seconds is not None:
            if not isinstance(max_seconds, (int, float)) or not math.isfinite(max_seconds) or max_seconds <= 0:
                raise ApiError("bad_request", "max_seconds must be positive", 400)

        tune = self.radio.tune
        if path:
            full_path = os.path.abspath(os.path.expanduser(path))
            _, fext = os.path.splitext(full_path)
            if not fext:
                full_path += ext
                fext = ext
            if fext.lower() not in allowed_formats:
                raise ApiError("bad_request", f"format {fext} not allowed", 400)
        else:
            rec_dir = os.path.abspath(os.path.expanduser(directory or self.record_dir))
            if ext.lower() not in allowed_formats:
                raise ApiError("bad_request", f"format {ext} not allowed", 400)
            if name:
                stamp = time.strftime("%Y%m%d", time.gmtime())
                rendered = name.replace("{date}", stamp).replace("{mode}", tune.mode)
                fname = _safe(rendered)
                if not fname.lower().endswith(ext.lower()):
                    fname += ext
            else:
                fname = default_recording_name(tune.freq_hz, tune.mode, ext)
            full_path = os.path.join(rec_dir, fname)

        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        try:
            sink = make_file_sink(full_path)
            self.radio.start_recording_sink(sink)
        except OSError as e:
            raise ApiError("io_error", str(e), 500)
        except Exception as e:
            raise ApiError("bad_request", str(e), 400)

        with self._lock:
            self._rec_max = float(max_seconds) if max_seconds is not None else None
            self._rec_deadline = (self._clock() + self._rec_max) if self._rec_max is not None else None

        rec = self._recording_dict()
        self._on_event("recording", rec)
        return rec

    @command
    def record_stop(self) -> dict[str, Any] | None:
        return self._stop_recording_inner()

    def _stop_recording_inner(self) -> dict[str, Any] | None:
        with self._lock:
            self._rec_deadline = None
            self._rec_max = None
        info = self.radio.stop_recording_sink()
        self._on_event("recording", self._recording_dict())
        return info

    # ------------------------------------------------------------------
    # Status snapshot
    # ------------------------------------------------------------------

    @staticmethod
    def _tune_dict(t: TuneState) -> dict[str, Any]:
        return {
            "freq_hz": t.freq_hz,
            "mode": t.mode,
            "low_cut": t.low_cut,
            "high_cut": t.high_cut,
            "passband": t.passband,
            "squelch_level": t.squelch_level,
            "profile_id": t.profile_id,
            "dmr_filter": t.dmr_filter,
            "secondary_mod": t.secondary_mod,
        }

    def _recording_dict(self) -> dict[str, Any]:
        rec = self.radio.recording_status()
        with self._lock:
            rec_max = self._rec_max
            deadline = self._rec_deadline
        rec["max_seconds"] = rec_max
        rec["remaining_s"] = max(0.0, round(deadline - self._clock(), 1)) if deadline is not None else None
        return rec

    def dv_log(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self.dv.log_entries()]

    def clear_dv_log(self) -> None:
        self.dv.clear_log()

    def packet_log(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in list(self._packets)]

    def clear_packet_log(self) -> None:
        self._packets.clear()

    def status(self) -> dict[str, Any]:
        spec = self.radio.spec
        st = self.radio.state
        dv = self.radio.dv_metadata
        dv_snap = self.dv.snapshot()
        return {
            "app_version": __version__,
            "state": st,
            "connected": st == CONNECTED,
            "server": spec.label() if spec else None,
            "last_error": self.radio.last_error,
            "tune": self._tune_dict(self.radio.tune),
            "smeter_db": round(self.radio.smeter_db, 1) if self.radio.smeter_db is not None else None,
            "center_freq": self.radio.center_freq,
            "samp_rate": self.radio.samp_rate,
            "profiles": [
                {
                    "id": p.id,
                    "name": p.name,
                    "center_freq": p.center_freq,
                    "samp_rate": p.samp_rate,
                }
                for p in self.radio.profiles
            ],
            "modes": [
                {
                    "modulation": m.modulation,
                    "name": m.name,
                    "category": m.category,
                    "squelch": m.squelch,
                }
                for m in self.radio.modes
            ],
            "dv_metadata": (
                {
                    "protocol": dv.protocol,
                    "active": dv.active,
                    "slot": dv.slot,
                    "source": dv.source,
                    "target": dv.target,
                    "alias": dv.alias,
                    "mode": dv.mode,
                }
                if dv is not None
                else None
            ),
            "dv_slots": dv_snap["dmr_slots"],
            "recording": self._recording_dict(),
            "audio_output": self.radio.has_play_sink(),
        }

    def close(self) -> None:
        self._ticker_stop.set()
        if self._ticker is not None and self._ticker is not threading.current_thread():
            self._ticker.join(timeout=2.0)
        try:
            self.disconnect()
        except Exception:
            pass
        self._commands.close()
