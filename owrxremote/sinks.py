# SPDX-License-Identifier: GPL-3.0-or-later
"""Audio sinks receiving mono int16 blocks at the OpenWebRX+ stream rate.

All sinks share this interface (called from the radio worker thread):
    set_input_rate(rate_hz)   # called on (re)connect or standard<->HD switch
    write(samples_int16)
    close()

SoundCardSink   -> any output device (virtual cable, BlackHole, PulseAudio/PipeWire, speakers)
WavSink         -> 16-bit PCM WAV at the stream's native rate (12 kHz or 48 kHz HD)
M4aSink         -> AAC in an MP4 container (.m4a / .mp4) via PyAV (optional dependency)
"""

import collections
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import wave
from fractions import Fraction

import numpy as np

from .resample import StreamResampler

log = logging.getLogger(__name__)

try:
    import sounddevice as sd
    HAVE_SOUNDDEVICE = True
    _SD_ERROR = None
except Exception as e:
    sd = None
    HAVE_SOUNDDEVICE = False
    _SD_ERROR = str(e)

try:
    import av
    HAVE_PYAV = True
except Exception:
    av = None
    HAVE_PYAV = False


def sounddevice_error():
    return _SD_ERROR


PULSE_PREFIX = "pulse-sink:"


def _pactl_names(kind):
    if not sys.platform.startswith("linux") or not shutil.which("pactl"):
        return []
    try:
        res = subprocess.run(["pactl", "list", "short", kind], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return []
    names = []
    for line in res.stdout.splitlines():
        cols = line.split("\t")
        if len(cols) > 1:
            names.append(cols[1])
    return names


def list_pulse_sinks():
    return _pactl_names("sinks")


def list_pulse_sources():
    return _pactl_names("sources")


def _pactl_load(*args):
    if not shutil.which("pactl"):
        raise RuntimeError("pactl not found (install pulseaudio-utils / pipewire-pulse)")
    res = subprocess.run(["pactl", "load-module"] + list(args), capture_output=True, text=True, timeout=5)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "pactl load-module %s failed" % args[0])


def create_virtual_cable(name="OpenWebRX"):
    sink, source = name, name + "_RX"
    if sink not in list_pulse_sinks():
        _pactl_load("module-null-sink", "sink_name=%s" % sink, "sink_properties=device.description=%s" % sink)
    if source not in list_pulse_sources():
        _pactl_load(
            "module-remap-source",
            "master=%s.monitor" % sink,
            "source_name=%s" % source,
            "source_properties=device.description=%s-RX" % name,
        )
    return sink, source


def _pulse_pa_index():
    if not HAVE_SOUNDDEVICE:
        return None
    try:
        devs = sd.query_devices()
    except Exception as e:
        log.debug("could not query audio devices for pulse: %s", e)
        return None
    for want in ("pulse", "pipewire", "default"):
        for idx, dev in enumerate(devs):
            if dev["name"] == want and dev["max_output_channels"] > 0:
                return idx
    return None


def list_output_devices():
    if not HAVE_SOUNDDEVICE:
        return []
    out = []
    if _pulse_pa_index() is not None:
        for name in list_pulse_sinks():
            out.append((PULSE_PREFIX + name, "PulseAudio/PipeWire sink: %s" % name))
    try:
        apis = sd.query_hostapis()
        devs = sd.query_devices()
    except Exception as e:
        log.warning("could not query audio devices: %s", e)
        return out
    for dev in devs:
        if dev["max_output_channels"] < 1:
            continue
        api = apis[dev["hostapi"]]["name"]
        key = "%s|%s" % (dev["name"], api)
        label = "%s  [%s]" % (dev["name"], api)
        out.append((key, label))
    return out


def resolve_device(key):
    if not HAVE_SOUNDDEVICE or not key:
        return None
    if key.startswith(PULSE_PREFIX):
        return _pulse_pa_index()
    name, _, api = key.partition("|")
    try:
        apis = sd.query_hostapis()
        devs = sd.query_devices()
    except Exception as e:
        log.debug("could not query audio devices to resolve %s: %s", key, e)
        return None
    for idx, dev in enumerate(devs):
        if dev["max_output_channels"] < 1:
            continue
        if dev["name"] == name and apis[dev["hostapi"]]["name"] == api:
            return idx
    return None


def default_output_device_key():
    """Key (as in list_output_devices) of the system's default output device, or None."""
    if not HAVE_SOUNDDEVICE:
        return None
    try:
        dev = sd.query_devices(kind="output")
        api = sd.query_hostapis(dev["hostapi"])["name"]
    except Exception as e:
        log.debug("could not query default output device: %s", e)
        return None
    return "%s|%s" % (dev["name"], api)


def guess_virtual_cable(devices):
    needles = ("cable input", "vb-audio", "blackhole", "openwebrx", "loopback", "virtual", "null")
    for key, label in devices:
        low = label.lower()
        if any(n in low for n in needles):
            return key
    return None


class _Ring:
    def __init__(self, capacity):
        self._buf = np.zeros(capacity, dtype=np.float32)
        self._cap = capacity
        self._r = 0
        self._n = 0
        self._lock = threading.Lock()

    def __len__(self):
        return self._n

    def push(self, x):
        with self._lock:
            n = len(x)
            if n >= self._cap:
                x = x[-self._cap:]
                n = len(x)
            overflow = self._n + n - self._cap
            if overflow > 0:
                self._r = (self._r + overflow) % self._cap
                self._n -= overflow
            w = (self._r + self._n) % self._cap
            first = min(n, self._cap - w)
            self._buf[w:w + first] = x[:first]
            self._buf[:n - first] = x[first:]
            self._n += n

    def pull(self, out):
        with self._lock:
            n = min(len(out), self._n)
            first = min(n, self._cap - self._r)
            out[:first] = self._buf[self._r:self._r + first]
            out[first:n] = self._buf[:n - first]
            self._r = (self._r + n) % self._cap
            self._n -= n
            return n

    def discard_to(self, keep):
        with self._lock:
            if self._n > keep:
                drop = self._n - keep
                self._r = (self._r + drop) % self._cap
                self._n = keep

    def clear(self):
        with self._lock:
            self._r = self._n = 0


class SoundCardSink:
    """Plays receiver audio on an output device with clock-drift compensation."""

    TARGET_LATENCY = 0.50
    KP = 0.003
    KI = 2e-5
    FILL_TAU = 5.0
    INTEG_BAND = 0.3
    LATE_WINDOW = 20.0
    LATE_RESET = 2.0
    TRIM_LIMIT = 0.005
    BLOCK_SECONDS = 0.02
    DEVICE_LATENCY = 0.12
    FADE_SECONDS = 0.005
    FLUSH_IDLE_SECONDS = 0.18
    LIMIT_KNEE = 0.9

    def __init__(self, device_key, gain=1.0):
        if not HAVE_SOUNDDEVICE:
            raise RuntimeError("sounddevice/PortAudio not available: %s" % _SD_ERROR)
        self.device_key = device_key
        self.gain = float(gain)
        self._stream = None
        self._resampler = None
        self._ring = None
        self._out_rate = None
        self._channels = 1
        self._primed = False
        self._fill_ema = 0.0
        self._integ = 0.0
        self._t_in = 0.0
        self._last_write_t = 0.0
        self._late_min = collections.deque()
        self._clock = time.monotonic
        self.underruns = 0

    def set_input_rate(self, rate):
        idx = resolve_device(self.device_key)
        if idx is None:
            raise RuntimeError("audio device not found: %s" % self.device_key.split("|")[0])
        if self.device_key.startswith(PULSE_PREFIX):
            os.environ["PULSE_SINK"] = self.device_key[len(PULSE_PREFIX):]
        else:
            os.environ.pop("PULSE_SINK", None)
        info = sd.query_devices(idx)
        out_rate = int(info["default_samplerate"]) or 48000
        channels = max(1, min(2, int(info["max_output_channels"])))
        if (
            self._stream is not None
            and out_rate == self._out_rate
            and self._resampler
            and abs(self._resampler.in_rate - rate) < 1e-6
        ):
            return
        self._close_stream()
        self._out_rate = out_rate
        self._channels = channels
        self._resampler = StreamResampler(rate, out_rate)
        self._ring = _Ring(int(out_rate * 6))
        self._primed = False
        self._fill_ema = 0.0
        self._integ = 0.0
        self._t_in = 0.0
        self._last_write_t = 0.0
        self._late_min.clear()
        self._fade = np.linspace(0.0, 1.0, max(2, int(out_rate * self.FADE_SECONDS)), dtype=np.float32)
        self._fade_in = True
        self._stream = sd.OutputStream(
            device=idx,
            samplerate=out_rate,
            channels=channels,
            dtype="float32",
            blocksize=int(out_rate * self.BLOCK_SECONDS),
            latency=max(self.DEVICE_LATENCY, float(info.get("default_high_output_latency", 0.0))),
            callback=self._callback,
        )
        self._stream.start()
        log.info(
            "sound card '%s' opened at %d Hz, %d ch, block %d, latency %.0f ms, resampler=%s",
            info["name"],
            out_rate,
            channels,
            self._stream.blocksize,
            1000.0 * self._stream.latency,
            self._resampler.backend,
        )

    def write(self, samples):
        if self._stream is None:
            return
        self._last_write_t = self._clock()
        x = samples.astype(np.float32) * (self.gain / 32768.0)
        rate = self._out_rate
        target = self.TARGET_LATENCY * rate
        dt = len(samples) / self._resampler.in_rate
        fill = len(self._ring)
        if fill > 4 * target:
            self._ring.discard_to(int(target))
            fill = len(self._ring)
        if not self._primed and fill == 0:
            # Starting a fresh prime (initial connect, squelch reopen, or mode/profile switch):
            # do not count the preceding silent gap as packet lateness.
            self._late_min.clear()
            self._t_in = self._clock()
        late = self._lateness(dt)
        level = fill + late * rate
        if not self._primed:
            y = self._limit(self._resampler.process(x, 1.0 - self._integ))
            self._ring.push(y)
            if level >= target:
                keep = int(target + len(y) - late * rate)
                if keep > 0:
                    self._ring.discard_to(keep)
                    self._fill_ema = target
                    self._primed = True
                else:
                    self._ring.clear()
            return
        a = min(1.0, dt / self.FILL_TAU)
        self._fill_ema += a * (level - self._fill_ema)
        err = (self._fill_ema - target) / target
        if abs(err) < self.INTEG_BAND:
            self._integ = float(np.clip(self._integ + self.KI * err * dt, -self.TRIM_LIMIT, self.TRIM_LIMIT))
        trim = float(np.clip(1.0 - self.KP * err - self._integ, 1.0 - 2 * self.TRIM_LIMIT, 1.0 + 2 * self.TRIM_LIMIT))
        self._ring.push(self._limit(self._resampler.process(x, trim)))

    def _lateness(self, dt):
        now = self._clock()
        late = now - self._t_in
        self._t_in += dt
        q = self._late_min
        if q and late - q[0][1] > self.LATE_RESET:
            q.clear()
        while q and q[-1][1] >= late:
            q.pop()
        q.append((now, late))
        while q[0][0] < now - self.LATE_WINDOW:
            q.popleft()
        return late - q[0][1]

    def _limit(self, y):
        a = np.abs(y)
        over = a > self.LIMIT_KNEE
        if over.any():
            head = 1.0 - self.LIMIT_KNEE
            y = y.copy()
            y[over] = np.sign(y[over]) * (self.LIMIT_KNEE + head * np.tanh((a[over] - self.LIMIT_KNEE) / head))
        return y

    def close(self):
        self._close_stream()

    def stats(self):
        if self._ring is None or not self._out_rate:
            return {}
        return {
            "buffer_ms": 1000.0 * len(self._ring) / self._out_rate,
            "trim_ppm": -1e6 * self._integ,
            "underruns": self.underruns,
        }

    def _callback(self, outdata, frames, time_info, status):
        mono = np.zeros(frames, dtype=np.float32)
        if (
            not self._primed
            and self._ring is not None
            and len(self._ring) > 0
            and (self._clock() - self._last_write_t) >= self.FLUSH_IDLE_SECONDS
        ):
            # Short transmission ended before reaching TARGET_LATENCY: flush what is buffered.
            self._primed = True
            self._fade_in = True
        if self._primed:
            got = self._ring.pull(mono)
            if self._fade_in:
                n = min(got, len(self._fade))
                mono[:n] *= self._fade[:n]
                self._fade_in = False
            if got < frames:
                self.underruns += 1
                n = min(got, len(self._fade))
                mono[got - n:got] *= self._fade[::-1][len(self._fade) - n:]
                self._primed = False
                self._fade_in = True
        outdata[:] = mono[:, None] if self._channels > 1 else mono.reshape(-1, 1)

    def _close_stream(self):
        s, self._stream = self._stream, None
        if s is not None:
            try:
                s.stop()
                s.close()
            except Exception as e:
                log.debug("closing sound stream: %s", e)


def _numbered(path, n):
    if n == 0:
        return path
    root, ext = os.path.splitext(path)
    return "%s_%d%s" % (root, n, ext)


def _reserve_file(path, part=0):
    while True:
        candidate = _numbered(path, part)
        try:
            return candidate, open(candidate, "xb"), part
        except FileExistsError:
            part += 1


class WavSink:
    """16-bit mono PCM at the stream's native rate (rotates on rate change or 1 GiB)."""

    MAX_DATA_BYTES = 1024 * 1024 * 1024

    def __init__(self, path):
        self.path = path
        self._wav = None
        self._rate = None
        self._part = 0
        self.frames = 0
        self.current_path, self._file, self._part = _reserve_file(path)
        self._elapsed = 0.0

    def set_input_rate(self, rate):
        rate = int(round(rate))
        if self._wav is not None and rate == self._rate:
            return
        if self._wav is not None:
            self._wav.close()
            self._file.close()
            self._part += 1
            self.current_path, self._file, self._part = _reserve_file(self.path, self._part)
        self._rate = rate
        self._wav = wave.open(self._file, "wb")
        self._wav.setnchannels(1)
        self._wav.setsampwidth(2)
        self._wav.setframerate(rate)
        log.info("recording WAV %s at %d Hz", self.current_path, rate)

    def write(self, samples):
        if self._wav is None:
            return
        if self._wav.getnframes() * 2 + len(samples) * 2 > self.MAX_DATA_BYTES:
            self._wav.close()
            self._file.close()
            self._wav = None
            self._part += 1
            self.current_path, self._file, self._part = _reserve_file(self.path, self._part)
            self.set_input_rate(self._rate)
        self._wav.writeframesraw(samples.astype("<i2", copy=False).tobytes())
        self.frames += len(samples)
        self._elapsed += len(samples) / self._rate

    @property
    def rate(self):
        return self._rate

    def write_silence(self, seconds):
        if self._wav is None or seconds <= 0:
            return
        n = int(round(seconds * self._rate))
        block = np.zeros(min(n, self._rate * 10), dtype="<i2").tobytes()
        while n > 0:
            k = min(n, len(block) // 2)
            self.write(np.frombuffer(block[: 2 * k], dtype="<i2"))
            n -= k

    def seconds(self):
        return self._elapsed

    def close(self):
        if self._wav is not None:
            try:
                self._wav.close()
            finally:
                self._wav = None
                self._file.close()
        self._file.close()


class M4aSink:
    """AAC audio in an MP4 container (.m4a or .mp4). Requires PyAV."""

    OUT_RATE = 48000
    BITRATE = 64000

    def __init__(self, path):
        if not HAVE_PYAV:
            raise RuntimeError("MP4/M4A recording needs PyAV: pip install av")
        self.path = path
        self._container = None
        self._stream = None
        self._resampler = None
        self._in_rate = None
        self._pts = 0
        self._part = 0
        self.frames = 0
        self.current_path, self._file, self._part = _reserve_file(path)
        self._elapsed = 0.0

    def set_input_rate(self, rate):
        rate = int(round(rate))
        if self._container is not None and rate == self._in_rate:
            return
        if self._container is not None:
            self._finish()
            self._part += 1
            self.current_path, self._file, self._part = _reserve_file(self.path, self._part)
        self._in_rate = rate
        self._pts = 0
        self._container = av.open(self._file, mode="w", format="mp4")
        self._stream = self._container.add_stream("aac", rate=self.OUT_RATE)
        cc = self._stream.codec_context
        try:
            cc.layout = "mono"
        except Exception:
            pass
        cc.bit_rate = self.BITRATE
        self._resampler = av.AudioResampler(format="fltp", layout="mono", rate=self.OUT_RATE)
        log.info("recording AAC/MP4 %s (%d Hz in, %d Hz out)", self.current_path, rate, self.OUT_RATE)

    def write(self, samples):
        if self._container is None:
            return
        arr = np.ascontiguousarray(samples.astype(np.int16, copy=False)).reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(arr, format="s16", layout="mono")
        frame.sample_rate = self._in_rate
        frame.pts = self._pts
        frame.time_base = Fraction(1, self._in_rate)
        self._pts += arr.shape[1]
        self.frames += arr.shape[1]
        self._elapsed += arr.shape[1] / self._in_rate
        for f in self._resampler.resample(frame):
            for packet in self._stream.encode(f):
                self._container.mux(packet)

    def seconds(self):
        return self._elapsed

    def _finish(self):
        try:
            for f in self._resampler.resample(None):
                for packet in self._stream.encode(f):
                    self._container.mux(packet)
            for packet in self._stream.encode(None):
                self._container.mux(packet)
        finally:
            self._container.close()
            self._container = None
            self._file.close()

    def close(self):
        if self._container is not None:
            self._finish()
        self._file.close()


class BufferedFileSink:
    """Bounded recording writer. Overflow fails visibly instead of losing audio silently."""

    MAX_BYTES = 4 * 1024 * 1024

    def __init__(self, sink):
        self._sink = sink
        self.supports_silence = hasattr(sink, "write_silence")
        self.path = sink.path
        self._queue = queue.Queue(maxsize=256)
        self._error = None
        self._bytes = 0
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="owrx-recording", daemon=True)
        self._thread.start()

    @property
    def current_path(self):
        return self._sink.current_path

    @property
    def rate(self):
        return self._sink.rate if hasattr(self._sink, "rate") else self._sink._in_rate

    def _submit(self, method, value, wait=False, size=0):
        from concurrent.futures import Future
        future = Future() if wait else None
        with self._lock:
            if self._error is not None:
                raise RuntimeError("recording writer failed: %s" % self._error)
            if self._bytes + size > self.MAX_BYTES:
                raise RuntimeError("recording storage cannot keep up with audio")
            self._bytes += size
            try:
                self._queue.put_nowait((method, value, future, size))
            except queue.Full:
                self._bytes -= size
                raise RuntimeError("recording storage cannot keep up with audio")
        if future is not None:
            future.result()

    def _run(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            method, value, future, size = item
            try:
                if self._error is not None:
                    raise RuntimeError(str(self._error))
                getattr(self._sink, method)(value)
            except Exception as exc:
                with self._lock:
                    self._error = exc
                if future is not None:
                    future.set_exception(exc)
            else:
                if future is not None:
                    future.set_result(None)
            finally:
                with self._lock:
                    self._bytes -= size

    def set_input_rate(self, rate):
        self._submit("set_input_rate", rate, wait=True)

    def write(self, samples):
        self._submit("write", samples.copy(), size=samples.nbytes)

    def write_silence(self, seconds):
        if hasattr(self._sink, "write_silence"):
            self._submit("write_silence", seconds, wait=True)

    def seconds(self):
        return self._sink.seconds()

    def close(self):
        if self._thread.is_alive():
            self._queue.put(None)
            self._thread.join()
        self._sink.close()
        if self._error is not None:
            raise RuntimeError("recording writer failed: %s" % self._error)


def make_file_sink(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".wav":
        return BufferedFileSink(WavSink(path))
    if ext in (".m4a", ".mp4", ".aac"):
        return BufferedFileSink(M4aSink(path if ext != ".aac" else os.path.splitext(path)[0] + ".m4a"))
    raise ValueError("unsupported file type %r (use .wav, .m4a or .mp4)" % ext)


def default_recording_name(freq_hz, mode, ext):
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    if freq_hz >= 30_000_000:
        return "owrx_%s_%.4fMHz_%s%s" % (stamp, freq_hz / 1_000_000.0, mode, ext)
    return "owrx_%s_%.3fkHz_%s%s" % (stamp, freq_hz / 1000.0, mode, ext)
