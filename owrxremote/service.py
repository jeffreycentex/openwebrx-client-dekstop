# SPDX-License-Identifier: GPL-3.0-or-later
"""Qt-free application service (`OwrxService`).

Single entry point for connect, disconnect, profile switching, tuning,
recording, and DSP controls. The GUI, HTTP API, Hamlib rigctld, and headless
mode all drive this class so state stays synchronized everywhere.
"""

from __future__ import annotations

from collections import deque
import dataclasses
import io
import logging
import math
import os
import queue
import re
import ssl
import threading
import time
from typing import Any, Callable
import wave

import numpy as np

from . import __version__
from .commands import CommandQueue, command
from .dv import DvTracker, HdArtTracker
from .radio import BUSY, CONNECTED, FAILED, IDLE, RadioController
from .resample import StreamResampler
from .sinks import SoundCardSink, default_recording_name, make_file_sink
from .state import (
    DECODERS,
    DIGITAL_VOICE_MODES,
    MIN_FREQ_HZ,
    HdImage,
    PacketMessage,
    ServerSpec,
    TuneState,
    normalize_mode,
)

log = logging.getLogger(__name__)

TICK_SECONDS = 0.5
PACKET_LOG_LIMIT = 500
_SAFE = re.compile(r"[^A-Za-z0-9._+-]+")

# Friendly API decoder name -> OpenWebRX+ `secondary_mod` key.
DECODER_ALIASES: dict[str, str] = {
    "aprs": "packet",
    "packet": "packet",
    "acars": "acars",
    "vdl2": "vdl2",
    "meshtastic": "meshtastic",
    "meshcore": "meshcore",
}

# Friendly API mode name -> PacketMessage.mode canonical string.
PACKET_MODE_ALIASES: dict[str, str] = {
    "aprs": "APRS",
    "packet": "APRS",
    "acars": "ACARS",
    "vdl2": "VDL2",
    "meshtastic": "Meshtastic",
    "meshcore": "MeshCore",
    "ais": "AIS",
    "sonde": "SONDE",
    "radiosonde": "SONDE",
}


def _s_meter_str(dbm: float | None) -> str | None:
    if dbm is None or not math.isfinite(dbm):
        return None
    # Standard HF S-meter scale: S9 = -73 dBm, 6 dB per S-unit.
    if dbm >= -73.0:
        over = int(round(dbm + 73.0))
        return "S9" if over <= 0 else f"S9+{over}"
    s = int(round(9.0 + (dbm + 73.0) / 6.0))
    return f"S{max(0, min(9, s))}"


def _normalize_decoder_key(name: str) -> str:
    low = str(name or "").strip().lower()
    if low == "":
        return ""
    if low in DECODER_ALIASES:
        return DECODER_ALIASES[low]
    raise ApiError(
        "bad_request",
        f"unsupported decoder {name!r}; expected one of: aprs, acars, vdl2, meshtastic, meshcore",
        400,
    )


def _normalize_packet_mode(name: str) -> str:
    low = str(name or "").strip().lower()
    if low in PACKET_MODE_ALIASES:
        return PACKET_MODE_ALIASES[low]
    raise ApiError(
        "bad_request",
        f"unsupported packet mode {name!r}; expected one of: aprs, acars, vdl2, meshtastic, meshcore, ais, sonde",
        400,
    )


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
        self._packet_lock = threading.Lock()
        self._packets: deque[tuple[int, PacketMessage]] = deque(maxlen=PACKET_LOG_LIMIT)
        self._packet_seq: int = 0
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
        elif kind in ("config", "profiles"):
            with self._state_cv:
                self._state_cv.notify_all()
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
            with self._packet_lock:
                if payload.mode == "MeshCore" and any(
                    payload.is_repeat(p) for _, p in list(self._packets)[:20]
                ):
                    return
                self._packet_seq += 1
                self._packets.appendleft((self._packet_seq, payload))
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
                # Wait briefly (within the remaining wait budget) for initial config & full profiles list
                settle_deadline = min(deadline, self._clock() + 2.0)
                while self.radio.state == CONNECTED:
                    if self.radio.center_freq is not None and self.radio.profiles_received:
                        break
                    rem = settle_deadline - self._clock()
                    if rem <= 0:
                        break
                    self._state_cv.wait(timeout=min(0.1, rem))

        return self.status()

    @command
    def _connect_cmd(self, spec: ServerSpec) -> None:
        self.dv.clear_live()
        self.radio.connect(spec)

    @command
    def disconnect(self) -> dict[str, Any]:
        was_connected = self.radio.state != IDLE
        rec_stopped = self._stop_recording_inner()
        self.dv.clear_live()
        self.radio.disconnect()
        return {
            "was_connected": was_connected,
            "recording_stopped": rec_stopped,
            "status": self.status(),
        }

    def select_profile(self, profile_id: str, *, wait: float = 0.0) -> dict[str, Any]:
        if not profile_id or not isinstance(profile_id, str):
            raise ApiError("bad_request", "profile_id is required", 400)
        if not isinstance(wait, (int, float)) or not math.isfinite(wait) or wait < 0 or wait > 30:
            raise ApiError("bad_request", "wait must be between 0 and 30 seconds", 400)
        resolved = self._select_profile_cmd(profile_id)
        if wait > 0 and self.radio.state == CONNECTED:
            deadline = self._clock() + float(wait)
            with self._state_cv:
                while self.radio.state == CONNECTED:
                    if self.radio.current_profile_id == resolved and self.radio.center_freq is not None:
                        break
                    rem = deadline - self._clock()
                    if rem <= 0:
                        break
                    self._state_cv.wait(timeout=min(0.1, rem))
        return self.status()

    @command
    def _select_profile_cmd(self, profile_id: str) -> str:
        resolved = profile_id.strip()
        profiles = self.radio.profiles
        if profiles and not any(p.id == resolved for p in profiles):
            # Allow matching by exact display name (case-insensitive)
            low = resolved.lower()
            matches = [p.id for p in profiles if p.name.strip().lower() == low]
            if len(matches) == 1:
                resolved = matches[0]
            elif len(matches) > 1:
                raise ApiError("bad_request", f"ambiguous profile name: {profile_id!r}", 400)
            else:
                # Also allow matching the short suffix after '|' if unambiguous
                suffix_matches = [p.id for p in profiles if p.profile_id.lower() == low]
                if len(suffix_matches) == 1:
                    resolved = suffix_matches[0]
                elif self.radio.profiles_received:
                    raise ApiError("bad_request", f"unknown profile: {profile_id!r}", 400)
        self.radio.select_profile(resolved)
        return resolved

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
            dec_key = _normalize_decoder_key(secondary_mod)
            target = target.with_decoder(dec_key)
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
    def configure_dsp(
        self,
        *,
        bandpass_enabled: bool | None = None,
        bandpass_center: float | None = None,
        bandpass_width: float | None = None,
        notch_enabled: bool | None = None,
        notch_center: float | None = None,
        notch_width: float | None = None,
        nr: bool | None = None,
        nr_threshold: int | None = None,
    ) -> dict[str, Any]:
        cur = self.radio.dsp_status()
        bp_en = cur["bandpass_enabled"] if bandpass_enabled is None else bool(bandpass_enabled)
        bp_c = cur["bandpass_center"] if bandpass_center is None else int(round(bandpass_center))
        bp_w = cur["bandpass_width"] if bandpass_width is None else int(round(bandpass_width))
        if bp_c <= 0 or bp_w <= 0:
            raise ApiError("bad_request", "bandpass_center and bandpass_width must be positive", 400)
        if any(v is not None for v in (bandpass_enabled, bandpass_center, bandpass_width)):
            self.radio.set_audio_bandpass(bp_en, bp_c, bp_w)

        n_en = cur["notch_enabled"] if notch_enabled is None else bool(notch_enabled)
        n_c = cur["notch_center"] if notch_center is None else int(round(notch_center))
        n_w = cur["notch_width"] if notch_width is None else int(round(notch_width))
        if n_c <= 0 or n_w <= 0:
            raise ApiError("bad_request", "notch_center and notch_width must be positive", 400)
        if any(v is not None for v in (notch_enabled, notch_center, notch_width)):
            self.radio.set_audio_notch(n_en, n_c, n_w)

        if nr is not None or nr_threshold is not None:
            nr_en = cur["nr"] if nr is None else bool(nr)
            nr_thr = cur["nr_threshold"] if nr_threshold is None else int(nr_threshold)
            self.radio.set_server_nr(nr_en, nr_thr)

        return self.radio.dsp_status()

    @command
    def set_audio_mute(self, muted: bool) -> dict[str, Any]:
        self.radio.set_muted(bool(muted))
        return {"output": self.radio.has_play_sink(), "muted": self.radio.muted}

    def capture_audio_clip(
        self,
        *,
        seconds: float = 10.0,
        source: str = "recent",
        raw: bool = False,
        rate: int = 48000,
    ) -> bytes:
        if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or not (0.5 <= seconds <= 60.0):
            raise ApiError("bad_request", "seconds must be between 0.5 and 60", 400)
        if source not in ("recent", "live"):
            raise ApiError("bad_request", "source must be 'recent' or 'live'", 400)
        if rate not in (8000, 16000, 24000, 48000):
            raise ApiError("bad_request", "rate must be one of 8000, 16000, 24000, 48000", 400)

        if source == "recent":
            in_rate, pcm = self.radio.recent_audio(float(seconds), raw=raw)
            if in_rate <= 0 or not pcm:
                # Return a valid empty/silent WAV if no audio has arrived yet
                return self._encode_wav(b"", rate)
            pcm_out = self._resample_pcm(pcm, in_rate, rate)
            return self._encode_wav(pcm_out, rate)

        # Live capture: collect `seconds` of audio from a temporary subscription
        try:
            q = self.radio.subscribe_audio(raw=raw)
        except RuntimeError as e:
            raise ApiError("conflict", str(e), 409) from e
        chunks: list[bytes] = []
        resampler: StreamResampler | None = None
        cur_rate: int | None = None
        target_bytes = int(round(float(seconds) * rate)) * 2
        got_bytes = 0
        deadline = self._clock() + float(seconds) + 5.0
        try:
            while got_bytes < target_bytes:
                rem = deadline - self._clock()
                if rem <= 0:
                    break
                try:
                    item = q.get(timeout=min(0.25, rem))
                except queue.Empty:
                    continue
                if item is None:
                    break
                in_rate, chunk = item
                if not chunk:
                    continue
                if abs(float(in_rate) - float(rate)) >= 1e-3:
                    if resampler is None or cur_rate != in_rate:
                        resampler = StreamResampler(in_rate, rate)
                        cur_rate = in_rate
                    samples = np.frombuffer(chunk, dtype="<i2").astype(np.float32) / 32768.0
                    out = resampler.process(samples)
                    chunk = np.clip(np.rint(out * 32767.0), -32768, 32767).astype("<i2").tobytes()
                if chunk:
                    chunks.append(chunk)
                    got_bytes += len(chunk)
        finally:
            self.radio.unsubscribe_audio(q)

        pcm_out = b"".join(chunks)[:target_bytes]
        return self._encode_wav(pcm_out, rate)

    @staticmethod
    def _resample_pcm(pcm: bytes, in_rate: int, out_rate: int) -> bytes:
        if not pcm or abs(float(in_rate) - float(out_rate)) < 1e-3:
            return pcm
        resampler = StreamResampler(in_rate, out_rate)
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        out = resampler.process(samples)
        return np.clip(np.rint(out * 32767.0), -32768, 32767).astype("<i2").tobytes()

    @staticmethod
    def _encode_wav(pcm: bytes, rate: int) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(int(rate))
            wf.writeframes(pcm)
        return buf.getvalue()

    def start_decoder(
        self,
        decoder: str,
        *,
        freq_hz: float | None = None,
        freq_khz: float | None = None,
        mesh_channels: list[str] | None = None,
    ) -> dict[str, Any]:
        dec_key = _normalize_decoder_key(decoder)
        if not dec_key:
            raise ApiError("bad_request", "decoder is required", 400)
        if mesh_channels is not None:
            if not isinstance(mesh_channels, list) or not all(isinstance(c, str) for c in mesh_channels):
                raise ApiError("bad_request", "mesh_channels must be a list of strings", 400)
            self.set_mesh_channels(mesh_channels)
        # Default to the decoder's primary channel if no frequency was specified
        if freq_hz is None and freq_khz is None:
            dec = DECODERS.get(dec_key)
            if dec is not None and dec.channels:
                freq_hz = float(dec.channels[0])
        res = self.tune(freq_hz=freq_hz, freq_khz=freq_khz, secondary_mod=dec_key)
        return {"tune": res["tune"], "decoders": self.decoders_status()}

    def stop_decoder(self) -> dict[str, Any]:
        was_active = bool(self.radio.tune.secondary_mod)
        res = self.tune(secondary_mod="")
        return {"was_active": was_active, "tune": res["tune"], "decoders": self.decoders_status()}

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
                now = time.gmtime()
                spec = self.radio.spec
                rendered = (
                    name.replace("{date}", time.strftime("%Y%m%d", now))
                    .replace("{time}", time.strftime("%H%M%SZ", now))
                    .replace("{freq_khz}", f"{tune.freq_hz / 1000.0:.1f}")
                    .replace("{mode}", tune.mode)
                    .replace("{server}", spec.label() if spec else "owrx")
                )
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

    def query_dv_log(
        self,
        *,
        protocol: str | None = None,
        since: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        return self.dv.query_log(protocol=protocol, since=since, limit=limit)

    def dv_status(self) -> dict[str, Any]:
        snap = self.dv.snapshot()
        tune = self.radio.tune
        return {
            "mode": tune.mode,
            "dmr_filter": tune.dmr_filter,
            "audio_service_id": tune.audio_service_id,
            "supported_modes": list(DIGITAL_VOICE_MODES.keys()) + ["HDR"],
            "seq": snap["seq"],
            "metadata": snap["latest"],
            "dmr_slots": snap["dmr_slots"],
        }

    def clear_dv_log(self) -> None:
        self.dv.clear_log()

    def packet_log(self) -> list[dict[str, Any]]:
        with self._packet_lock:
            items = list(self._packets)
        return [{**p.to_dict(), "seq": seq} for seq, p in items]

    def query_packets(
        self,
        *,
        mode: str | None = None,
        since: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        want_mode = _normalize_packet_mode(mode) if mode else None
        with self._packet_lock:
            cur_seq = self._packet_seq
            items = list(self._packets)
        oldest_seq = items[-1][0] if items else cur_seq
        truncated = bool(since is not None and items and since < oldest_seq - 1)
        if want_mode is not None:
            items = [(s, p) for s, p in items if p.mode == want_mode]
        if since is not None:
            items = [(s, p) for s, p in items if s > since]
        if limit is not None and limit >= 0:
            items = items[:limit]
        return {
            "mode": want_mode,
            "seq": cur_seq,
            "count": len(items),
            "truncated": truncated,
            "entries": [{**p.to_dict(), "seq": s} for s, p in items],
        }

    def clear_packet_log(self, mode: str | None = None) -> int:
        if not mode:
            with self._packet_lock:
                n = len(self._packets)
                self._packets.clear()
                return n
        want_mode = _normalize_packet_mode(mode)
        with self._packet_lock:
            before = len(self._packets)
            kept = [(s, p) for s, p in self._packets if p.mode != want_mode]
            self._packets.clear()
            self._packets.extend(kept)
            return before - len(self._packets)

    def decoders_status(self) -> dict[str, Any]:
        with self._packet_lock:
            counts: dict[str, int] = {}
            for _, p in self._packets:
                counts[p.mode] = counts.get(p.mode, 0) + 1
            cur_seq = self._packet_seq
        active = self.radio.tune.secondary_mod
        mesh_channels = self.radio.mesh_channels
        available: dict[str, Any] = {}
        for key, dec in DECODERS.items():
            api_name = "aprs" if key == "packet" else key
            entry: dict[str, Any] = {
                "secondary_mod": key,
                "label": dec.label,
                "mode": dec.mode,
                "raw": dec.raw,
                "channels_hz": list(dec.channels),
                "count": counts.get(dec.label, 0),
            }
            if key == "meshcore":
                entry["mesh_channels"] = mesh_channels
            available[api_name] = entry
        return {
            "active": ("aprs" if active == "packet" else active) or None,
            "secondary_mod": active or None,
            "seq": cur_seq,
            "counts": counts,
            "mesh_channels": mesh_channels,
            "available": available,
        }

    def bookmarks(self) -> list[dict[str, Any]]:
        return [
            {
                "name": bm.name,
                "freq_hz": bm.freq_hz,
                "modulation": bm.modulation,
                "decoder": bm.decoder or None,
                "source": bm.source,
            }
            for bm in self.radio.bookmarks
        ]

    def status(self, *, compact: bool = False) -> dict[str, Any]:
        spec = self.radio.spec
        st = self.radio.state
        dv = self.radio.dv_metadata
        dv_snap = self.dv.snapshot()
        smeter = round(self.radio.smeter_db, 1) if self.radio.smeter_db is not None else None
        has_play = self.radio.has_play_sink()
        profs = self.radio.profiles
        modes = self.radio.modes
        out: dict[str, Any] = {
            "app_version": __version__,
            "state": st,
            "connected": st == CONNECTED,
            "server": spec.label() if spec else None,
            "last_error": self.radio.last_error,
            "tune": self._tune_dict(self.radio.tune),
            "smeter_db": smeter,
            "s_meter_dbm": smeter,
            "s_meter": _s_meter_str(smeter),
            "center_freq": self.radio.center_freq,
            "samp_rate": self.radio.samp_rate,
            "session": None,
            "profile_count": len(profs),
            "mode_count": len(modes),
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
            "dv": self.dv_status(),
            "decoders": self.decoders_status(),
            "dsp": self.radio.dsp_status(),
            "recording": self._recording_dict(),
            "audio_output": has_play,
            "audio": {"output": has_play, "muted": self.radio.muted},
            "data": None,
            "flamp": None,
        }
        if not compact:
            out["profiles"] = [
                {
                    "id": p.id,
                    "name": p.name,
                    "center_freq": p.center_freq,
                    "samp_rate": p.samp_rate,
                }
                for p in profs
            ]
            out["modes"] = [
                {
                    "modulation": m.modulation,
                    "name": m.name,
                    "category": m.category,
                    "squelch": m.squelch,
                }
                for m in modes
            ]
        return out

    def close(self) -> None:
        self._ticker_stop.set()
        if self._ticker is not None and self._ticker is not threading.current_thread():
            self._ticker.join(timeout=2.0)
        try:
            self.radio.close_audio_streams()
        except Exception:
            pass
        try:
            self.disconnect()
        except Exception:
            pass
        self._commands.close()
