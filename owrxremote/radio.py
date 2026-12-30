# SPDX-License-Identifier: GPL-3.0-or-later
"""OpenWebRX+ transport controller (`RadioController`).

One worker thread owns the single multiplexed WebSocket connection:
- Text frames: handshake, JSON config/profiles/modes/bookmarks/smeter/metadata
- Binary frames: waterfall FFT (0x01), mono audio (0x02), HD audio (0x04/0x06)

Never call connect()/disconnect() while holding a lock that the event callback
may acquire. All emitted events are observational and non-blocking.
"""

from __future__ import annotations

from collections import deque
import json
import logging
import queue
import socket
import ssl
import threading
import time
from dataclasses import replace
from typing import Any, Callable, Iterable

import numpy as np

from . import meshcore
from .dsp import AudioFilter, DEFAULT_AUDIO_BANDPASS, DEFAULT_AUDIO_NOTCH, DEFAULT_SERVER_NR
from .protocol import (
    BIN_AUDIO,
    BIN_HD_AUDIO,
    BIN_HD_STEREO,
    BIN_WATERFALL,
    ImaAdpcmCodec,
    connection_properties_message,
    decode_audio_frame,
    decode_fft_frame,
    dsp_control_message,
    dsp_start_message,
    handshake_message,
    parse_dv_metadata,
    parse_handshake_reply,
    parse_hd_image,
    parse_packet_message,
    select_profile_message,
    set_frequency_message,
    smeter_to_db,
)
from .state import (
    DECODERS,
    SQUELCH_DISABLED_DB,
    Bookmark,
    DvMetadata,
    ModeSpec,
    ProfileInfo,
    ServerSpec,
    TuneState,
    contains_well,
    mode_to_owrx,
    normalize_mode,
)
from .wsclient import WebSocketClient, WebSocketClosed, WebSocketError

log = logging.getLogger(__name__)

IDLE = "idle"
CONNECTING = "connecting"
CONNECTED = "connected"
RECONNECTING = "reconnecting"
BUSY = "busy"
FAILED = "failed"

RECONNECT_INITIAL_DELAY_S = 1.0
RECONNECT_MAX_DELAY_S = 30.0
RECONNECT_DELAY_S = RECONNECT_INITIAL_DELAY_S
BUSY_DELAY_S = 15.0
DEAD_CONNECTION_TIMEOUT_S = 15.0
PROFILE_SWITCH_PENALTY_WINDOW_S = 10.0
PROFILE_SWITCH_SAFE_CEILING = 24.0
MAX_GAP_SILENCE_S = 30.0 * 60.0
AUDIO_RING_SECONDS = 60.0
MAX_AUDIO_STREAMS = 4


class _AudioRing:
    """Thread-safe bounded 60-second mono int16 PCM ring buffer."""

    def __init__(self, max_seconds: float = AUDIO_RING_SECONDS) -> None:
        self._max_seconds = float(max_seconds)
        self._lock = threading.Lock()
        self._rate: int | None = None
        self._chunks: deque[bytes] = deque()
        self._total_samples: int = 0

    def push(self, pcm_bytes: bytes, rate: int) -> None:
        if not pcm_bytes:
            return
        n = len(pcm_bytes) // 2
        with self._lock:
            if self._rate != rate:
                self._rate = rate
                self._chunks.clear()
                self._total_samples = 0
            self._chunks.append(pcm_bytes)
            self._total_samples += n
            max_samples = int(self._max_seconds * rate)
            while self._total_samples > max_samples and self._chunks:
                dropped = self._chunks.popleft()
                self._total_samples -= len(dropped) // 2

    def read_recent(self, seconds: float) -> tuple[int, bytes]:
        with self._lock:
            if self._rate is None or not self._chunks:
                return 0, b""
            rate = self._rate
            want_bytes = int(round(seconds * rate)) * 2
            if want_bytes <= 0:
                return rate, b""
            collected: list[bytes] = []
            got = 0
            for chunk in reversed(self._chunks):
                collected.append(chunk)
                got += len(chunk)
                if got >= want_bytes:
                    break
            collected.reverse()
            raw = b"".join(collected)
            if len(raw) > want_bytes:
                raw = raw[-want_bytes:]
            return rate, raw

    def clear(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._total_samples = 0
            self._rate = None


def _to_mono_int16_bytes(samples: np.ndarray) -> bytes:
    if samples.ndim == 2:
        mono = np.rint(samples.astype(np.float32).mean(axis=1)).clip(-32768, 32767).astype("<i2")
        return mono.tobytes()
    return np.asarray(samples, dtype="<i2").tobytes()


class RadioController:
    """Single-worker OpenWebRX+ client driving audio sinks, waterfall, and telemetry."""

    def __init__(
        self,
        on_event: Callable[[str, Any], None] | None = None,
        on_waterfall: Callable[[np.ndarray, int, int], None] | None = None,
        output_rate: int = 12000,
        hd_output_rate: int = 48000,
        clock: Callable[[], float] = time.monotonic,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._on_event = on_event or (lambda kind, payload: None)
        self._on_waterfall = on_waterfall
        self._output_rate = int(output_rate)
        self._hd_output_rate = int(hd_output_rate)
        self._clock = clock
        self._ssl_context = ssl_context

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._worker: threading.Thread | None = None

        self._spec: ServerSpec | None = None
        self._state: str = IDLE
        self._last_error: str | None = None
        self._peer_ip: str = ""
        self._server_version: str = ""

        # Receiver state
        self._tune = TuneState()
        self._server_nr: tuple[bool, int] = DEFAULT_SERVER_NR
        self._audio_bp: tuple[bool, int, int] = DEFAULT_AUDIO_BANDPASS
        self._audio_notch: tuple[bool, int, int] = DEFAULT_AUDIO_NOTCH
        self._bp_filter = AudioFilter(notch=False)
        self._notch_filter = AudioFilter(notch=True)

        # Server-advertised capabilities and SDR profile state
        self._config: dict[str, Any] = {}
        self._profiles: dict[str, ProfileInfo] = {}
        self._profile_order: list[str] = []
        self._profiles_received: bool = False
        self._modes: dict[str, ModeSpec] = {}
        self._bookmarks: list[Bookmark] = []
        self._smeter_db: float | None = None
        self._dv_metadata: DvMetadata | None = None
        self._active_rate: int | None = None

        # Pending mutations applied by the worker thread between messages
        self._dirty_tune = False
        self._dirty_nr = False
        self._has_user_tune = False
        self._last_dsp_params: dict[str, Any] = {}
        self._pending_profile: str | None = None
        self._pending_is_tuning = False         # we picked it to reach a frequency, not the user
        self._mesh_channels = meshcore.hashtag_channels(meshcore.DEFAULT_HASHTAGS)
        self._awaiting_profile_config: str | None = None
        self._awaiting_profile_since: float = 0.0
        self._pending_center_freq: int | None = None
        self._last_profile_switch_t: float = -1e9
        self._profile_switch_score: float = 0.0
        self._profile_switch_warned: bool = False
        self.min_profile_switch_s: float = 0.0  # set >0 (e.g. 1.0) in production to avoid bot-ban
        self.dead_connection_timeout_s: float = DEAD_CONNECTION_TIMEOUT_S
        self.reconnect_initial_delay_s: float = RECONNECT_INITIAL_DELAY_S
        self.reconnect_max_delay_s: float = RECONNECT_MAX_DELAY_S
        self._connected_in_session: bool = False

        # Audio sinks (two playback outputs + one recording sink)
        self._play_sinks: list[Any] = [None, None]
        self._muted: bool = False
        self._rec_sink: Any = None
        self._rec_gap_start: float | None = None
        self._rec_gap_seconds: float = 0.0
        self._rec_waiting: bool = False
        self._raw_audio_tap: Callable[[np.ndarray, int], None] | None = None
        self._raw_ring = _AudioRing(AUDIO_RING_SECONDS)
        self._dsp_ring = _AudioRing(AUDIO_RING_SECONDS)
        self._audio_subs: list[tuple[queue.Queue[tuple[int, bytes] | None], bool]] = []

    # ------------------------------------------------------------------
    # Properties (thread-safe snapshots)
    # ------------------------------------------------------------------

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    @property
    def peer_ip(self) -> str:
        with self._lock:
            return self._peer_ip

    @property
    def spec(self) -> ServerSpec | None:
        with self._lock:
            return self._spec

    @property
    def tune(self) -> TuneState:
        with self._lock:
            return self._tune

    @property
    def smeter_db(self) -> float | None:
        with self._lock:
            return self._smeter_db

    @property
    def dv_metadata(self) -> DvMetadata | None:
        with self._lock:
            return self._dv_metadata

    @property
    def profiles(self) -> list[ProfileInfo]:
        with self._lock:
            return [self._profiles[pid] for pid in self._profile_order if pid in self._profiles]

    @property
    def profiles_received(self) -> bool:
        with self._lock:
            return self._profiles_received

    @property
    def modes(self) -> list[ModeSpec]:
        with self._lock:
            return list(self._modes.values())

    @property
    def bookmarks(self) -> list[Bookmark]:
        with self._lock:
            return list(self._bookmarks)

    @property
    def center_freq(self) -> int | None:
        with self._lock:
            cf = self._config.get("center_freq")
            return int(cf) if cf is not None else None

    @property
    def samp_rate(self) -> int | None:
        with self._lock:
            sr = self._config.get("samp_rate")
            return int(sr) if sr is not None else None

    @property
    def active_rate(self) -> int | None:
        with self._lock:
            return self._active_rate

    @property
    def current_profile_id(self) -> str:
        with self._lock:
            return self._current_profile_full_id()

    @property
    def mesh_channels(self) -> list[str]:
        with self._lock:
            return [meshcore.PUBLIC.name] + [ch.name for ch in self._mesh_channels]

    def set_waterfall_callback(self, cb: Callable[[np.ndarray, int, int], None] | None) -> None:
        with self._lock:
            self._on_waterfall = cb

    def set_raw_audio_tap(self, cb: Callable[[np.ndarray, int], None] | None) -> None:
        with self._lock:
            self._raw_audio_tap = cb

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def connect(self, spec: ServerSpec) -> None:
        self.disconnect()
        with self._lock:
            self._spec = spec
            self._last_error = None
            self._peer_ip = ""
            self._config.clear()
            self._profiles.clear()
            self._profile_order.clear()
            self._profiles_received = False
            self._modes.clear()
            self._bookmarks.clear()
            self._smeter_db = None
            self._dv_metadata = None
            self._active_rate = None
            self._stop.clear()
            self._wake.clear()
            self._state = CONNECTING
        self._emit("state", (CONNECTING, spec.label()))
        self._worker = threading.Thread(target=self._run_worker, name="owrx-radio", daemon=True)
        self._worker.start()

    def disconnect(self) -> None:
        self._stop.set()
        self._wake.set()
        w = self._worker
        if w is not None and w is not threading.current_thread():
            w.join(timeout=5.0)
        self._worker = None
        with self._lock:
            prev = self._state
            self._state = IDLE
            self._active_rate = None
            if self._rec_sink is not None and self._rec_gap_start is None:
                self._rec_gap_start = self._clock()
        if prev != IDLE:
            self._emit("state", (IDLE, ""))

    # ------------------------------------------------------------------
    # Tuning, profile & DSP controls
    # ------------------------------------------------------------------

    def set_tune(self, tune: TuneState) -> TuneState:
        with self._lock:
            old = self._tune
            self._tune = tune
            if tune.profile_id and tune.profile_id != old.profile_id:
                self._pending_profile = tune.profile_id
                self._pending_is_tuning = False
            else:
                # Check if frequency is outside current profile and another known profile covers it
                cf = self._config.get("center_freq")
                sr = self._config.get("samp_rate")
                if cf is not None and sr is not None:
                    span = (int(cf) - int(sr) // 2, int(cf) + int(sr) // 2)
                    new_channel = bool(tune.secondary_mod) and (
                        (tune.secondary_mod, tune.freq_hz) != (old.secondary_mod, old.freq_hz)
                    )
                    if not (span[0] <= tune.freq_hz <= span[1]):
                        match = self._find_profile_for_freq(tune.freq_hz)
                        if match is not None:
                            self._pending_profile = match
                            self._pending_is_tuning = True
                        elif self._config.get("allow_center_freq_changes"):
                            self._pending_center_freq = tune.freq_hz
                    elif (
                        new_channel
                        and not contains_well(span, tune.freq_hz)
                        and (match := self._find_profile_for_freq(tune.freq_hz, well=True)) is not None
                    ):
                        # Decoders need a clean signal, which receivers' filters spoil near the edges.
                        self._pending_profile = match
                        self._pending_is_tuning = True
                    elif self._pending_is_tuning:
                        self._pending_profile = None    # tuned back before the switch went out
            self._dirty_tune = True
            self._has_user_tune = True
            self._wake.set()
            snap = self._tune
        self._emit("tune", snap)
        return snap

    def select_profile(self, profile_id: str) -> None:
        with self._lock:
            self._pending_profile = profile_id
            self._pending_is_tuning = False
            self._has_user_tune = False
            # On the profile we already have, only the decoder is left to turn off.
            self._dirty_tune = profile_id == self._current_profile_full_id()
            self._tune = replace(self._tune.with_decoder(""), profile_id=profile_id, audio_service_id=0)
            self._wake.set()

    def set_mesh_channels(self, hashtags: Iterable[str]) -> None:
        """MeshCore channels to read besides Public."""
        channels = meshcore.hashtag_channels(hashtags)
        with self._lock:
            self._mesh_channels = channels

    def set_server_nr(self, enabled: bool, threshold: int = 0) -> None:
        with self._lock:
            self._server_nr = (bool(enabled), int(threshold))
            self._dirty_nr = True
            self._wake.set()

    def set_audio_bandpass(self, enabled: bool, center: int, width: int) -> None:
        with self._lock:
            self._audio_bp = (bool(enabled), int(center), int(width))

    def set_audio_notch(self, enabled: bool, center: int, width: int) -> None:
        with self._lock:
            self._audio_notch = (bool(enabled), int(center), int(width))

    def dsp_status(self) -> dict[str, Any]:
        with self._lock:
            bp_en, bp_c, bp_w = self._audio_bp
            n_en, n_c, n_w = self._audio_notch
            nr_en, nr_thr = self._server_nr
        return {
            "bandpass_enabled": bp_en,
            "bandpass_center": bp_c,
            "bandpass_width": bp_w,
            "notch_enabled": n_en,
            "notch_center": n_c,
            "notch_width": n_w,
            "nr": nr_en,
            "nr_threshold": nr_thr,
        }

    @property
    def muted(self) -> bool:
        with self._lock:
            return self._muted

    def set_muted(self, muted: bool) -> bool:
        with self._lock:
            self._muted = bool(muted)
            return self._muted

    def recent_audio(self, seconds: float, *, raw: bool = False) -> tuple[int, bytes]:
        ring = self._raw_ring if raw else self._dsp_ring
        return ring.read_recent(seconds)

    def subscribe_audio(self, *, raw: bool = False) -> queue.Queue[tuple[int, bytes] | None]:
        with self._lock:
            if len(self._audio_subs) >= MAX_AUDIO_STREAMS:
                raise RuntimeError(f"maximum of {MAX_AUDIO_STREAMS} concurrent audio streams reached")
            q: queue.Queue[tuple[int, bytes] | None] = queue.Queue(maxsize=64)
            self._audio_subs.append((q, bool(raw)))
            return q

    def unsubscribe_audio(self, q: queue.Queue[tuple[int, bytes] | None]) -> None:
        with self._lock:
            self._audio_subs = [(sub, r) for sub, r in self._audio_subs if sub is not q]

    def close_audio_streams(self) -> None:
        with self._lock:
            subs = list(self._audio_subs)
            self._audio_subs.clear()
        for q, _ in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass

    def _push_audio_subs(self, rate: int, pcm_bytes: bytes, *, raw: bool) -> None:
        with self._lock:
            subs = [q for q, is_raw in self._audio_subs if is_raw == raw]
        for q in subs:
            try:
                q.put_nowait((rate, pcm_bytes))
            except queue.Full:
                # Drop oldest frame so slow HTTP clients never stall radio audio
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait((rate, pcm_bytes))
                except queue.Full:
                    pass

    # ------------------------------------------------------------------
    # Audio & recording sinks
    # ------------------------------------------------------------------

    def set_play_sink(self, slot: int, sink: Any) -> None:
        if slot not in (0, 1):
            raise ValueError("playback slot must be 0 or 1")
        with self._lock:
            old = self._play_sinks[slot]
            self._play_sinks[slot] = sink
            rate = self._active_rate
        if sink is not None and rate is not None:
            try:
                sink.set_input_rate(rate)
            except Exception as e:
                log.warning("playback sink %d failed to open: %s", slot, e)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

    def has_play_sink(self) -> bool:
        with self._lock:
            return any(s is not None for s in self._play_sinks)

    def start_recording_sink(self, sink: Any) -> None:
        with self._lock:
            if self._rec_sink is not None:
                raise RuntimeError("recording already active")
            self._rec_sink = sink
            self._rec_gap_start = None
            self._rec_gap_seconds = 0.0
            self._rec_waiting = self._active_rate is None
            rate = self._active_rate
        if rate is not None:
            sink.set_input_rate(rate)

    def stop_recording_sink(self) -> dict[str, Any] | None:
        with self._lock:
            sink = self._rec_sink
            self._rec_sink = None
            gap_s = self._rec_gap_seconds
            self._rec_gap_start = None
            self._rec_gap_seconds = 0.0
            self._rec_waiting = False
        if sink is None:
            return None
        err = None
        try:
            sink.close()
        except Exception as e:
            err = str(e)
        return {
            "path": sink.current_path,
            "seconds": round(float(sink.seconds()), 2),
            "gap_seconds": round(float(gap_s), 2),
            "error": err,
        }

    def recording_status(self) -> dict[str, Any]:
        with self._lock:
            sink = self._rec_sink
            if sink is None:
                return {"active": False, "path": None, "seconds": 0.0, "gap_seconds": 0.0, "waiting_for_audio": False}
            return {
                "active": True,
                "path": sink.current_path,
                "seconds": round(float(sink.seconds()), 2),
                "gap_seconds": round(float(self._rec_gap_seconds), 2),
                "waiting_for_audio": self._rec_waiting,
            }

    # ------------------------------------------------------------------
    # Worker loop
    # ------------------------------------------------------------------

    def _emit(self, kind: str, payload: Any) -> None:
        try:
            self._on_event(kind, payload)
        except Exception:
            log.exception("event callback failed for %s", kind)

    def _set_state(self, state: str, detail: str = "", error: str | None = None) -> None:
        with self._lock:
            self._state = state
            if error is not None:
                self._last_error = error
        self._emit("state", (state, detail))

    def _find_profile_for_freq(self, freq_hz: int, well: bool = False) -> str | None:
        """The narrowest other profile covering `freq_hz`: visited ones first, then
        ones whose name says so. `well` leaves out frequencies near the edges."""
        current = self._current_profile_full_id()
        found: list[tuple[bool, int, str]] = []
        for pid in self._profile_order:
            p = self._profiles.get(pid)
            if p is None or p.span is None or pid == current:
                continue
            lo, hi = p.span
            if contains_well(p.span, freq_hz) if well else lo <= freq_hz <= hi:
                # For `well`, the width matters more than whether we've been there.
                found.append((not well and p.min_freq is None, hi - lo, pid))
        return min(found)[2] if found else None

    def _run_worker(self) -> None:
        first_attempt = True
        retry_delay = self.reconnect_initial_delay_s
        while not self._stop.is_set():
            with self._lock:
                spec = self._spec
            if spec is None:
                return

            if not first_attempt:
                self._set_state(RECONNECTING, spec.label())
            first_attempt = False
            self._connected_in_session = False

            ws = WebSocketClient()
            try:
                ws.connect(
                    spec.host,
                    spec.port,
                    path=spec.path,
                    tls=spec.tls,
                    timeout=10.0,
                    ssl_context=self._ssl_context,
                )
                with self._lock:
                    self._peer_ip = ws.peer_ip

                ws.send_text(handshake_message("owrxremote"))
                kind, msg = ws.recv()
                if kind != "text" or not isinstance(msg, str) or parse_handshake_reply(msg) is None:
                    raise WebSocketError(f"unexpected OpenWebRX handshake reply: {msg!r}")
                reply = parse_handshake_reply(msg) or {}
                with self._lock:
                    self._server_version = reply.get("version", "")

                ws.settimeout(0.25)

                outcome = self._session_loop(ws, spec)
                if self._connected_in_session:
                    retry_delay = self.reconnect_initial_delay_s
                if outcome == "busy":
                    self._set_state(BUSY, "server busy", error="Too many clients")
                    self._wait_retry(BUSY_DELAY_S)
                    continue
                if outcome == "banned":
                    self._set_state(FAILED, "client address banned", error="Client address banned")
                    return
                if self._stop.is_set():
                    return
            except ssl.SSLError as e:
                self._set_state(FAILED, f"TLS error: {e}", error=f"TLS error: {e}")
                return
            except (WebSocketError, WebSocketClosed, OSError) as e:
                if self._stop.is_set():
                    return
                if self._connected_in_session:
                    retry_delay = self.reconnect_initial_delay_s
                log.warning("OpenWebRX+ connection error (%s): %s", spec.label(), e)
                with self._lock:
                    self._last_error = str(e)
                    if self._rec_sink is not None and self._rec_gap_start is None:
                        self._rec_gap_start = self._clock()
                self._set_state(RECONNECTING, str(e))
                self._wait_retry(retry_delay)
                retry_delay = min(self.reconnect_max_delay_s, retry_delay * 2.0)
            finally:
                ws.close()

    def _wait_retry(self, seconds: float) -> None:
        deadline = self._clock() + seconds
        while not self._stop.is_set() and self._clock() < deadline:
            self._stop.wait(timeout=min(0.2, max(0.01, deadline - self._clock())))

    def _session_loop(self, ws: WebSocketClient, spec: ServerSpec) -> str:
        audio_codecs = {
            BIN_AUDIO: ImaAdpcmCodec(),
            BIN_HD_AUDIO: ImaAdpcmCodec(),
            BIN_HD_STEREO: ImaAdpcmCodec(),
        }
        fft_codec = ImaAdpcmCodec()
        config_received = False
        last_rx_t = self._clock()
        with self._lock:
            self._last_dsp_params = {}
            self._awaiting_profile_config = None
            if self._server_nr[0]:
                self._dirty_nr = True

        def _reset_audio_codecs() -> None:
            for c in audio_codecs.values():
                c.reset()

        while not self._stop.is_set():
            # Apply pending profile / center-freq / tune / NR changes
            if config_received:
                if self._flush_pending(ws, spec):
                    _reset_audio_codecs()

            try:
                kind, payload = ws.recv()
            except socket.timeout:
                if self.dead_connection_timeout_s > 0 and (self._clock() - last_rx_t) >= self.dead_connection_timeout_s:
                    raise WebSocketError(f"no data received for {self.dead_connection_timeout_s:.0f}s")
                continue
            last_rx_t = self._clock()

            if kind == "text":
                assert isinstance(payload, str)
                try:
                    obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                mtype = obj.get("type")
                val = obj.get("value")

                if mtype == "backoff":
                    reason = str(obj.get("reason", "backoff"))
                    if "banned" in reason.lower():
                        return "banned"
                    return "busy"

                elif mtype == "config" and isinstance(val, dict):
                    first_config = not config_received
                    self._handle_config(val)
                    config_received = True
                    if first_config:
                        ws.send_text(connection_properties_message(self._output_rate, self._hd_output_rate))
                        ws.send_text(dsp_start_message())
                        self._connected_in_session = True
                        self._set_state(CONNECTED, spec.label())
                    # Reset ADPCM decoder state and cached DSP params on profile/config change
                    _reset_audio_codecs()
                    with self._lock:
                        self._last_dsp_params = {}
                    if self._flush_pending(ws, spec):
                        _reset_audio_codecs()

                elif mtype == "profiles" and isinstance(val, list):
                    self._handle_profiles(val)

                elif mtype == "modes" and isinstance(val, list):
                    self._handle_modes(val)

                elif mtype == "bookmarks" and isinstance(val, list):
                    self._handle_bookmarks(val)

                elif mtype == "smeter" and isinstance(val, (int, float)):
                    db = smeter_to_db(float(val))
                    with self._lock:
                        self._smeter_db = db
                    self._emit("smeter", db)

                elif mtype == "metadata" and isinstance(val, dict):
                    image = parse_hd_image(val)
                    if image is not None:
                        self._emit("hd_image", image)
                        continue
                    dv = parse_dv_metadata(val)
                    if dv is not None:
                        with self._lock:
                            self._dv_metadata = dv
                        self._emit("dv_metadata", dv)

                elif mtype == "secondary_demod" and isinstance(val, dict):
                    with self._lock:
                        cur_hz = self._tune.freq_hz
                        channels = self._mesh_channels
                    pkt = parse_packet_message(val, freq_hz=cur_hz, mesh_channels=channels)
                    if pkt is not None:
                        self._emit("packet", pkt)

                elif mtype in ("log_message", "sdr_error", "demodulator_error"):
                    if mtype == "log_message" and "locked" in str(val).lower():
                        with self._lock:
                            self._awaiting_profile_config = None
                    self._emit("log", f"[{mtype}] {val}")

            else:
                assert isinstance(payload, bytes)
                if not payload:
                    continue
                tag, body = payload[0], payload[1:]
                if tag == BIN_WATERFALL:
                    self._handle_waterfall(body, fft_codec)
                elif tag == BIN_AUDIO:
                    self._handle_audio(body, audio_codecs[BIN_AUDIO], rate=self._output_rate, stereo=False)
                elif tag == BIN_HD_AUDIO:
                    self._handle_audio(body, audio_codecs[BIN_HD_AUDIO], rate=self._hd_output_rate, stereo=False)
                elif tag == BIN_HD_STEREO:
                    self._handle_audio(body, audio_codecs[BIN_HD_STEREO], rate=self._hd_output_rate, stereo=True)

        return "stopped"

    def _can_switch_profile(self, now: float) -> tuple[bool, float]:
        """Check min interval and OpenWebRX+ robotAlert score ceiling (< 30)."""
        if self.min_profile_switch_s <= 0:
            return True, 0.0
        dt = now - self._last_profile_switch_t
        if dt < self.min_profile_switch_s:
            return False, self._profile_switch_score
        decayed = max(0.0, self._profile_switch_score - max(0.0, dt - PROFILE_SWITCH_PENALTY_WINDOW_S))
        penalty = max(0.0, PROFILE_SWITCH_PENALTY_WINDOW_S - dt)
        projected = decayed + penalty
        if projected >= PROFILE_SWITCH_SAFE_CEILING:
            return False, projected
        return True, projected

    def _flush_pending(self, ws: WebSocketClient, spec: ServerSpec) -> bool:
        """Send pending control messages. Returns True if audio stream format may reset."""
        reset_audio = False
        with self._lock:
            pending_prof = self._pending_profile
            awaiting_prof = self._awaiting_profile_config
            pending_cf = self._pending_center_freq
            dirty_tune = self._dirty_tune
            dirty_nr = self._dirty_nr
            tune = self._tune
            nr_enabled, nr_threshold = self._server_nr
            cf = self._config.get("center_freq")
            sr = self._config.get("samp_rate")
            current_prof = self._current_profile_full_id()

        if pending_prof is not None and pending_prof != current_prof:
            now = self._clock()
            allowed, projected = self._can_switch_profile(now)
            if allowed:
                with self._lock:
                    self._pending_profile = None
                    self._awaiting_profile_config = pending_prof
                    self._awaiting_profile_since = now
                self._last_profile_switch_t = now
                self._profile_switch_score = projected
                self._profile_switch_warned = False
                ws.send_text(select_profile_message(pending_prof, spec.magic_key))
                return True  # wait for new profile's config (with center_freq) before sending offset_freq
            if not self._profile_switch_warned:
                self._profile_switch_warned = True
                self._emit("log", "Delaying profile switch to respect OpenWebRX+ rate limit")
            return False

        # Hold dspcontrol while waiting for the new profile's center_freq config message,
        # but expire after 5 s so a rejected/ignored profile switch never wedges tuning.
        if awaiting_prof is not None:
            if (self._clock() - self._awaiting_profile_since) < 5.0:
                return False
            with self._lock:
                self._awaiting_profile_config = None

        if pending_cf is not None:
            with self._lock:
                self._pending_center_freq = None
            ws.send_text(set_frequency_message(pending_cf, spec.magic_key))
            return True

        if dirty_tune and cf is not None:
            offset = int(tune.freq_hz - int(cf))
            if sr is not None:
                half = int(sr) // 2
                offset = max(-half, min(half, offset))
            sq_val: int | float = (
                int(round(tune.squelch_level))
                if abs(tune.squelch_level - round(tune.squelch_level)) < 1e-6
                else float(tune.squelch_level)
            )
            params: dict[str, Any] = {
                "offset_freq": offset,
                "mod": mode_to_owrx(tune.mode),
                "low_cut": int(tune.low_cut),
                "high_cut": int(tune.high_cut),
                "squelch_level": sq_val,
                "secondary_mod": tune.secondary_mod if tune.secondary_mod else False,
            }
            if tune.secondary_mod in DECODERS:
                params["squelch_level"] = int(SQUELCH_DISABLED_DB)  # it would starve them of weak signals
            if tune.is_raw:
                params.update(mod="empty", low_cut=None, high_cut=None)
            if tune.mode == "DMR":
                params["dmr_filter"] = int(tune.dmr_filter)
            if tune.mode == "HDR":
                params["audio_service_id"] = int(tune.audio_service_id)
            with self._lock:
                sent = self._last_dsp_params
                delta = {k: v for k, v in params.items() if k not in sent or sent[k] != v}
                self._last_dsp_params.update(delta)
                self._dirty_tune = False
            if delta:
                ws.send_text(dsp_control_message(**delta))
                if "mod" in delta:
                    reset_audio = True

        if dirty_nr:
            ws.send_text(dsp_control_message(nr_enabled=nr_enabled, nr_threshold=nr_threshold))
            with self._lock:
                self._dirty_nr = False

        return reset_audio

    def _current_profile_full_id(self) -> str:
        sdr_id = self._config.get("sdr_id")
        pid = self._config.get("profile_id")
        if sdr_id and pid:
            return f"{sdr_id}|{pid}"
        return ""

    def _handle_config(self, cfg: dict[str, Any]) -> None:
        hold_only = False
        uncovered_mhz: float | None = None
        with self._lock:
            self._config.update(cfg)
            full_id = self._current_profile_full_id()
            cf = self._config.get("center_freq")
            sr = self._config.get("samp_rate")
            has_cf = "center_freq" in cfg
            if self._awaiting_profile_config is not None:
                if full_id == self._awaiting_profile_config and has_cf:
                    self._awaiting_profile_config = None
                else:
                    # First of two config messages during a profile switch (no new center_freq yet):
                    # hold the requested frequency/mode until the center_freq config arrives.
                    hold_only = True
                    snap_cfg = dict(self._config)
            if not hold_only and full_id and cf is not None and sr is not None:
                existing = self._profiles.get(full_id)
                name = existing.name if existing else full_id
                self._profiles[full_id] = ProfileInfo(
                    id=full_id, name=name, center_freq=int(cf), samp_rate=int(sr)
                )
                if full_id not in self._profile_order:
                    self._profile_order.append(full_id)
                # Preserve user's tuned frequency/mode across reconnects and config updates.
                lo = int(cf) - int(sr) // 2
                hi = int(cf) + int(sr) // 2
                in_span = lo <= self._tune.freq_hz <= hi
                if self._dirty_tune:
                    if in_span:
                        self._tune = replace(self._tune, profile_id=full_id)
                        if self._pending_profile is None:
                            self._pending_is_tuning = False
                    elif self._pending_is_tuning and self._pending_profile is None:
                        # The profile's name promised more than it covers. Now that its real
                        # range is known it won't match again, so this ends.
                        match = self._find_profile_for_freq(self._tune.freq_hz)
                        if match is not None:
                            self._pending_profile = match
                        else:
                            self._pending_is_tuning = False
                            uncovered_mhz = self._tune.freq_hz / 1e6
                elif self._has_user_tune and in_span:
                    self._tune = replace(self._tune, profile_id=full_id)
                    self._dirty_tune = True
                elif (
                    self._has_user_tune
                    and self._tune.profile_id
                    and self._tune.profile_id != full_id
                    and self._tune.profile_id in self._profiles
                ):
                    self._pending_profile = self._tune.profile_id
                    self._dirty_tune = True
                else:
                    start_freq = self._config.get("start_freq", cf)
                    start_mod = str(self._config.get("start_mod", "USB"))
                    t = self._tune.with_freq(int(start_freq)).with_decoder("")
                    if start_mod in DECODERS:
                        t = t.with_decoder(start_mod)
                    else:
                        t = t.with_mode(normalize_mode(start_mod) or t.mode)
                    self._tune = replace(t, profile_id=full_id, audio_service_id=0)
                    self._dirty_tune = True
            if not hold_only:
                snap_cfg = dict(self._config)
                snap_tune = self._tune
                snap_profiles = [self._profiles[k] for k in self._profile_order if k in self._profiles]
        if hold_only:
            self._emit("config", snap_cfg)
            return
        self._emit("config", snap_cfg)
        self._emit("profiles", snap_profiles)
        self._emit("tune", snap_tune)
        if uncovered_mhz is not None:
            self._emit("log", f"No profile on this receiver covers {uncovered_mhz:.4f} MHz")

    def _handle_profiles(self, items: list[dict[str, Any]]) -> None:
        with self._lock:
            new_order: list[str] = []
            for item in items:
                pid = str(item.get("id", ""))
                name = str(item.get("name", pid))
                if not pid:
                    continue
                new_order.append(pid)
                prev = self._profiles.get(pid)
                self._profiles[pid] = ProfileInfo(
                    id=pid,
                    name=name,
                    center_freq=prev.center_freq if prev else None,
                    samp_rate=prev.samp_rate if prev else None,
                )
            self._profile_order = new_order
            self._profiles_received = True
            snap = [self._profiles[k] for k in self._profile_order]
        self._emit("profiles", snap)

    def _handle_modes(self, items: list[dict[str, Any]]) -> None:
        with self._lock:
            self._modes = {}
            for item in items:
                if isinstance(item, dict) and item.get("modulation"):
                    ms = ModeSpec.from_owrx_dict(item)
                    self._modes[ms.modulation] = ms
            snap = list(self._modes.values())
        self._emit("modes", snap)

    def _handle_bookmarks(self, items: list[dict[str, Any]]) -> None:
        bms: list[Bookmark] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            freq = item.get("frequency")
            if isinstance(freq, (int, float)):
                bms.append(
                    Bookmark(
                        name=str(item.get("name", "")),
                        freq_hz=int(round(freq)),
                        modulation=str(item.get("modulation", "")),
                        source=str(item.get("source", "")),
                    )
                )
        with self._lock:
            self._bookmarks = bms
        self._emit("bookmarks", bms)

    def _handle_waterfall(self, body: bytes, fft_codec: ImaAdpcmCodec) -> None:
        with self._lock:
            comp = str(self._config.get("fft_compression", "none"))
            cf = self._config.get("center_freq")
            sr = self._config.get("samp_rate")
            cb = self._on_waterfall
        if cb is None or cf is None or sr is None:
            return
        bins = decode_fft_frame(body, comp, fft_codec)
        if bins.size > 0:
            try:
                cb(bins, int(cf), int(sr))
            except Exception:
                log.exception("waterfall callback failed")

    def _handle_audio(self, body: bytes, codec: ImaAdpcmCodec, rate: int, stereo: bool) -> None:
        with self._lock:
            comp = str(self._config.get("audio_compression", "none"))
            bp_cfg = self._audio_bp
            notch_cfg = self._audio_notch
            play_sinks = list(self._play_sinks)
            muted = self._muted
            rec_sink = self._rec_sink
            tap = self._raw_audio_tap
            rate_changed = self._active_rate != rate
            if rate_changed:
                self._active_rate = rate

        samples = decode_audio_frame(body, comp, codec, stereo=stereo)
        if samples.size == 0:
            return

        if tap is not None:
            try:
                tap(samples, rate)
            except Exception:
                log.exception("raw audio tap failed")

        raw_pcm = _to_mono_int16_bytes(samples)
        self._raw_ring.push(raw_pcm, rate)
        self._push_audio_subs(rate, raw_pcm, raw=True)

        # Local SciPy filters (bandpass + manual notch)
        try:
            samples = self._bp_filter.process(samples, rate, bp_cfg)
        except ValueError:
            pass
        try:
            samples = self._notch_filter.process(samples, rate, notch_cfg)
        except ValueError:
            pass

        dsp_pcm = _to_mono_int16_bytes(samples)
        self._dsp_ring.push(dsp_pcm, rate)
        self._push_audio_subs(rate, dsp_pcm, raw=False)

        # Playback sinks (muted skips local speakers without affecting recording or streams)
        if not muted:
            for sink in play_sinks:
                if sink is None:
                    continue
                try:
                    if rate_changed:
                        sink.set_input_rate(rate)
                    sink.write(samples)
                except Exception as e:
                    log.warning("playback sink write failed: %s", e)

        # Recording sink (with silence gap-fill on reconnect)
        if rec_sink is not None:
            try:
                if rate_changed or self._rec_waiting:
                    rec_sink.set_input_rate(rate)
                    with self._lock:
                        self._rec_waiting = False
                with self._lock:
                    gap_start = self._rec_gap_start
                    self._rec_gap_start = None
                if gap_start is not None and getattr(rec_sink, "supports_silence", False):
                    gap = min(MAX_GAP_SILENCE_S, max(0.0, self._clock() - gap_start))
                    if gap > 0.05:
                        rec_sink.write_silence(gap)
                        with self._lock:
                            self._rec_gap_seconds += gap
                rec_sink.write(samples)
            except Exception as e:
                log.error("recording failed: %s", e)
                with self._lock:
                    self._rec_sink = None
                try:
                    rec_sink.close()
                except Exception:
                    pass
                self._emit("recording_error", str(e))
