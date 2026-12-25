# OpenWebRX+ WebSocket Wire Protocol Specification

Reference server: [`luarvique/openwebrx`](https://github.com/luarvique/openwebrx) (OpenWebRX+).
This document is the shared protocol contract for both **OpenWebRX+ Desktop Client** (Python/PySide6) and a future **OpenWebRX+ iOS Client** (Swift/SwiftUI `OwrxKit`).

---

## 1. Transport & Endpoint

- **URL:** `ws://<host>:<port>/ws/` or `wss://<host>:<port>/ws/`
- **Default port:** `8073` (plaintext), `443` (TLS when no port is given).
- **Multiplexing:** All control messages, telemetry, waterfall FFT lines, and demodulated audio travel over **one** WebSocket connection:
  - **Text frames** (`opcode 0x1`): initial handshake, JSON control commands (client → server), and JSON state/telemetry/metadata messages (server → client).
  - **Binary frames** (`opcode 0x2`): 1-byte stream type prefix followed by payload bytes (server → client only; the server discards client binary frames).

---

## 2. Handshake & Session Initialization

1. Immediately after the WebSocket opens, the **client** sends a plain text handshake frame:
   ```text
   SERVER DE CLIENT client=owrxremote type=receiver
   ```
   *(Server parses `message[:16] == "SERVER DE CLIENT"` and space-separated `key=value` pairs; `type=receiver` attaches `OpenWebRxReceiverClient`.)*

2. The **server** replies with a plain text frame:
   ```text
   CLIENT DE SERVER server=openwebrx version=<openwebrx_version>
   ```

3. Immediately after the handshake, the server pushes initial JSON messages:
   - `receiver_details`: receiver metadata (name, location, etc.).
   - `config`: global settings (`fft_size`, `audio_compression`, `fft_compression`, `waterfall_scheme`, `waterfall_colors`, `waterfall_auto_levels`, `allow_center_freq_changes`, etc.) followed by active SDR profile settings (`sdr_id`, `profile_id`, `center_freq`, `samp_rate`, `start_freq`, `start_offset_freq`, `start_mod`, `tuning_step`, `waterfall_levels`, `initial_squelch_level`, `initial_nr_level`, `squelch_auto_margin`).
   - `features`: map of server feature availability booleans.
   - `modes`: list of available demodulator mode objects (see §5).
   - `profiles`: list of `{"id": "<sdr_id>|<profile_id>", "name": "<display name>"}`.
   - `bands`, `dial_frequencies`, `bookmarks`: frequency-range metadata for the active profile.

4. The **client** sends its audio sample rates and starts DSP:
   ```json
   {"type": "connectionproperties", "params": {"output_rate": 12000, "hd_output_rate": 48000}}
   ```
   ```json
   {"type": "dspcontrol", "action": "start"}
   ```
   Followed by `dspcontrol` `params` to set initial tuning/mode/passband/squelch.

---

## 3. Client → Server JSON Messages

### 3.1 `connectionproperties`
Sets connection-scoped audio rates (sent on connect, before or alongside `dspcontrol` start):
```json
{
  "type": "connectionproperties",
  "params": {
    "output_rate": 12000,
    "hd_output_rate": 48000
  }
}
```
- `output_rate`: typically 8000–12000 Hz (desktop/iOS default: `12000`).
- `hd_output_rate`: typically 36000–48000 Hz for WFM/BCFM (default: `48000`).

### 3.2 `dspcontrol`
Starts DSP (`"action": "start"`) and/or updates validated DSP properties (`"params": {...}`):
```json
{
  "type": "dspcontrol",
  "params": {
    "offset_freq": 74000,
    "mod": "usb",
    "low_cut": 150,
    "high_cut": 2750,
    "squelch_level": -150,
    "nr_enabled": false,
    "nr_threshold": 0
  }
}
```
Validated keys in `DspManager` (`owrx/dsp.py`):
| Key | Type | Meaning |
|---|---|---|
| `offset_freq` | `int` | Hz offset from active profile's `center_freq` (`freq_hz - center_freq`) |
| `mod` | `str` | Primary demodulator ID (e.g. `am`, `sam`, `lsb`, `usb`, `cw`, `nfm`, `wfm`, `bcfm`, `dmr`, `ysf`, `dstar`, `m17`) |
| `low_cut` | `float/int` | Lower passband edge in Hz relative to carrier |
| `high_cut` | `float/int` | Upper passband edge in Hz relative to carrier |
| `squelch_level` | `float/int` | Squelch threshold in dB (`-150` effectively disables squelch) |
| `nr_enabled` | `bool` | Server-side noise reduction on/off |
| `nr_threshold` | `int` | Server-side noise reduction threshold |
| `dmr_filter` | `int` | DMR timeslot bitmask (`3` = TS1+TS2, `1` = TS1 only, `2` = TS2 only, `0` = none) |
| `secondary_mod` | `str/bool` | Secondary digimode decoder ID (see §8) or `false` to disable |
| `secondary_offset_freq` | `int` | Secondary decoder frequency offset |
| `audio_service_id` | `int` | Service selector for multi-program modes (e.g. DAB) |

### 3.3 `selectprofile`
Switches the active SDR device and profile:
```json
{
  "type": "selectprofile",
  "params": {
    "profile": "<sdr_id>|<profile_id>",
    "key": "<optional_magic_key>"
  }
}
```
> **Important (Bot-Ban Protection):** OpenWebRX+ tracks `robotAlert` in `setProfile()`. Switching profiles more often than once every 10 seconds increments `robotAlert += (10 - dt)`; reaching `30` when `bot_ban_enabled` is true bans the client IP for 12 hours! Clients **must** debounce/rate-limit automatic profile switches.

### 3.4 `setfrequency`
Changes the SDR hardware center frequency directly (only honored if the server has `allow_center_freq_changes: true` and `key` matches `magic_key` if configured):
```json
{
  "type": "setfrequency",
  "params": {
    "frequency": 146520000,
    "key": "<optional_magic_key>"
  }
}
```

---

## 4. Server → Client JSON Messages

All JSON frames have `{"type": "<name>", "value": ...}` (except `backoff` which uses `{"type": "backoff", "reason": "..."}` and `chat_message`).

| `type` | Payload (`value`) | Notes |
|---|---|---|
| `config` | `dict` | Partial or full config merge; watch `center_freq`, `samp_rate`, `profile_id`, `sdr_id`, `audio_compression`, `fft_compression`, `fft_size`, `waterfall_levels`, `allow_center_freq_changes` |
| `profiles` | `list[{id, name}]` | Available profiles; `id` is `"<sdr_id>\|<profile_id>"` |
| `modes` | `list[ModeObj]` | Server-supported modes (see §5) |
| `smeter` | `float` | Linear power from `csdr squelch_and_smeter_cc`; display dB = `10 * log10(value)` (clamp when `value <= 0`) |
| `bookmarks` | `list[dict]` | Server/EIBI/RepeaterBook bookmarks in current profile span (`name`, `frequency`, `modulation`, `scannable`, etc.) |
| `dial_frequencies` | `list[dict]` | Bandplan dial markers |
| `bands` | `list[dict]` | Band boundaries (`name`, `low_bound`, `high_bound`, `tags`) |
| `metadata` | `dict` | Live digital voice or RDS metadata (see §7) |
| `receiver_details` | `dict` | Receiver name/callsign/location |
| `features` | `dict[str, bool]` | Feature flags |
| `clients` | `int` | Active client count |
| `cpuusage` | `float` | Server CPU % |
| `log_message` | `str` | Informational/warning message (e.g. locked profile notice) |
| `sdr_error` | `str` | SDR hardware unavailable/error |
| `demodulator_error` | `str` | Demodulator failed to start |
| `backoff` | *(top-level `reason`)* | `"Too many clients"` or `"Client address banned"` — stop aggressive reconnects |

---

## 5. Demodulation Modes (`modes` Message)

Each item in `modes`:
```json
{
  "modulation": "usb",
  "name": "USB",
  "type": "analog",
  "requirements": [],
  "squelch": true,
  "bandpass": {"low_cut": 150, "high_cut": 2750}
}
```

### Phase 1 Core Modes (AM, SSB, FM, CW)
| `modulation` | Label | Default Bandpass (Hz) | Squelch | Audio Stream |
|---|---|---|---|---|
| `am` | AM | `-4000 .. 4000` | Yes | Standard (`0x02`) |
| `sam` | SAM | `-4000 .. 4000` | Yes | Standard (`0x02`) |
| `lsb` | LSB | `-2750 .. -150` | Yes | Standard (`0x02`) |
| `usb` | USB | `150 .. 2750` | Yes | Standard (`0x02`) |
| `cw` | CW | `700 .. 900` | Yes | Standard (`0x02`) |
| `nfm` | FM | `-4000 .. 4000` | Yes | Standard (`0x02`) |
| `wfm` | WFM | `-75000 .. 75000` | Yes | HD Mono (`0x04`) |
| `bcfm` | BCFM | `None` (`ifRate: 192000`) | Yes | HD Stereo (`0x06`) |

### Future Digital Voice Modes (Server-Decoded)
| `modulation` | Label | Default Bandpass (Hz) | Server Requirement | Squelch | Audio Stream |
|---|---|---|---|---|---|
| `dmr` | DMR | `-6250 .. 6250` | `digital_voice_digiham` | No | Standard (`0x02`) |
| `ysf` | YSF | `-6250 .. 6250` | `digital_voice_digiham` | No | Standard (`0x02`) |
| `dstar` | D-Star | `-3250 .. 3250` | `digital_voice_digiham` | No | Standard (`0x02`) |
| `m17` | M17 | `-6250 .. 6250` | `digital_voice_m17` | No | Standard (`0x02`) |

---

## 6. Binary Frame Format

Every server binary frame has `byte[0] = stream_type`, `byte[1:] = payload`:

| `byte[0]` | Stream | Sample Rate | Format (`compression == "none"`) | Format (`compression == "adpcm"`) |
|---|---|---|---|---|
| `0x01` | Primary Waterfall FFT | — | Little-endian `float32[]` (dB) | Per-frame reset IMA-ADPCM → `int16[]`, drop first `10` samples (`COMPRESS_FFT_PAD_N`), divide by `100.0` → dB |
| `0x02` | Standard Audio (mono) | `output_rate` | Little-endian `int16[]` | Framed IMA-ADPCM with `"SYNC"` header (mono) |
| `0x03` | Secondary FFT | — | Same as `0x01` | Same as `0x01` |
| `0x04` | HD Audio (mono) | `hd_output_rate` | Little-endian `int16[]` | Framed IMA-ADPCM with `"SYNC"` header (mono) |
| `0x06` | HD Audio (stereo) | `hd_output_rate` | Interleaved L/R `int16[]` | Framed IMA-ADPCM with `"SYNC"` header (stereo) |

### 6.1 IMA-ADPCM Details (Exact Match to `AudioEngine.js`)
- Standard IMA index table (`[-1,-1,-1,-1,2,4,6,8,-1,-1,-1,-1,2,4,6,8]`) and 89-entry step table (`7 .. 32767`).
- Byte unpacking: **low nibble (`b & 0x0F`) first**, then **high nibble (`(b >> 4) & 0x0F`)**.
- **Nibble decode step**:
  1. `stepIndex = clamp(stepIndex + imaIndexTable[nibble], 0, 88)`
  2. `diff = (step >> 3) + (step>>2 if nibble&1) + (step>>1 if nibble&2) + (step if nibble&4)`; negate if `nibble & 8`
  3. `predictor = clamp(predictor + diff, -32768, 32767)`
  4. `step = imaStepTable[stepIndex]`
  5. emit `predictor`
- **Framed Audio Sync (`decodeWithSync` / `decodeStereoWithSync`)**:
  - Phase 0: Scan byte-by-byte for ASCII `"SYNC"` (`0x53 0x59 0x4E 0x43`).
  - Phase 1:
    - Mono: read 4 bytes → little-endian `int16 stepIndex, int16 predictor`; set `syncCounter = 1000`, enter Phase 2.
    - Stereo: read 8 bytes → little-endian `int16 ch1_stepIndex, ch1_predictor, ch2_stepIndex, ch2_predictor`; set `syncCounter = 1000`, enter Phase 2.
  - Phase 2:
    - Mono: decode 1 byte (2 samples) per iteration; decrement `syncCounter` (when pre-decrement value is `0`, i.e., after 1001 bytes = 2002 samples, return to Phase 0).
    - Stereo: decode 1 byte for ch1 (2 samples), then next byte for ch2 (2 samples); decrement `syncCounter` (after 1001 byte-pairs = 2002 stereo frames, return to Phase 0).

---

## 7. Digital Voice & RDS Metadata (`metadata` Message)

Server emits `{"type": "metadata", "value": {...}}` with a `"protocol"` discriminator:

- **DMR** (`protocol == "DMR"`):
  - `slot`: `0` or `1` (timeslot index; TS1/TS2)
  - `sync`: `"voice"` (active) or other/empty (idle)
  - `source`: numeric Radio ID; `talkeralias`: optional string; `additional`: optional RadioID.net lookup (`callsign`, `fname`, etc.)
  - `type`: `"group"` or `"direct"`
  - `target`: destination talkgroup / ID
  - `lat`, `lon`: optional coordinates
- **YSF** (`protocol == "YSF"`):
  - `mode`: e.g. `"V/D mode 1"`, `"V/D mode 2"`, `"Voice FR"`, `"Data FR"`
  - `source`: callsign; `up`, `down`: uplink/downlink repeaters; `lat`, `lon`
- **D-Star** (`protocol == "DSTAR"`):
  - `sync`: `"voice"`
  - `ourcall`, `yourcall`, `departure`, `destination`, `message`, `lat`, `lon`
- **M17** (`protocol == "M17"`):
  - `sync`: `"voice"`
  - `source`, `destination`
- **RDS** (`protocol == "RDS"`):
  - Broadcast FM station PS/RT/PI fields when tuned to `wfm` / `bcfm`.
- **HD Radio** (`mode == "HDR"`, no `protocol`):
  - `station`, `title`, `artist`, `genre`, `slogan`, `program`, `audio_services: [{id, name}]`
  - Pictures come as separate messages with `image` (ID), `file`, and `data` (base64 JPEG/PNG), without the text fields. File names starting with `SL` are station logos; others are artwork, which stations may send ahead of its song.

---

## 8. Message Decoders (`secondary_demod` Message)

Started with `secondary_mod`. Every value has a `mode`, and most have `freq` (Hz) and `timestamp` (ms).

| `secondary_mod` | `mod` | Cuts (Hz) | Value |
|---|---|---|---|
| `packet` | `nfm` | ±6250 | `mode: "APRS"`; `source`, `destination`, `path`, `lat`, `lon`, `comment`, `weather`, … |
| `acars` | `am` | ±6000 | `mode: "ACARS"`; `aircraft` (tail), `flight`, `type`, `message`, `lat`, `lon` |
| `vdl2` | `nfm` | ±12500 | `mode: "VDL2"`; as ACARS, plus `icao` |
| `meshtastic` | `empty` | `null` | `mode: "Meshtastic"`; `src`, `dst`, `longName`, `nickName`, `type` (missing when encrypted), `message`, `lat`, `lon`, `battery`, … |
| `meshcore` | `empty` | `null` | `mode: "LORA"`; `payload` (base64 raw packet) and `crc`. Only `crc == 1` is a real packet. |

- `empty` takes the raw signal and sends no audio. `low_cut` and `high_cut` must be sent as `null`.
- MeshCore packets are decoded by the client (`owrxremote/meshcore.py`): AES-128-ECB with an HMAC-SHA256 truncated to 2 bytes. A hashtag channel's key is the first 16 bytes of `SHA256("#name")`.
