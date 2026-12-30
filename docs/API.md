# OpenWebRX+ Desktop Client Control API (v1)

The API is a local HTTP/JSON interface for schedulers, scripts, and AI/MCP agents. It shares the same `/api/v1` contract as [KiwiSDR Remote](https://github.com/jeffreycentex/kiwisdr-remote), [Icom Remote](https://github.com/jeffreycentex/icom-remote), and [SDR Desktop Client](https://github.com/jeffreycentex/sdr-desktop-client), extended for OpenWebRX+'s SDR profiles, server-decoded digital voice modes, and server-side packet/mesh/aircraft decoders.

See [UNIFIED_API.md](UNIFIED_API.md) for the comprehensive cross-client specification covering all four desktop clients.

With this API, a program or agent can:

- connect to an OpenWebRX+ receiver by hostname, `host:port`, or URL (with optional `magic_key` / `password` and TLS), and disconnect
- list and switch SDR profiles (`GET` / `POST /api/v1/profiles`) and inspect server bookmarks (`GET /api/v1/bookmarks`)
- tune frequency, analog/digital-voice mode, passband, squelch, DMR timeslot filter, HD Radio program, and message decoders
- start and stop server-side message decoders and poll decoded messages incrementally for **APRS**, **ACARS**, **VDL2**, **Meshtastic**, and **MeshCore**
- inspect live **Digital Voice** metadata (**DMR**, **YSF**, **D-Star**, **M17**, **HDR/RDS**) and query deduplicated QSO history
- adjust receive DSP (local SciPy bandpass/notch + OpenWebRX+ server noise reduction) and mute local speakers without interrupting recording or streaming
- start and stop 16-bit WAV recordings
- capture bounded WAV audio clips (`recent` 60 s ring buffer or `live`) or stream live WAV audio over HTTP

The GUI shows every change the API makes, and API calls see every change made in the GUI. Both drive the same `OwrxService`.

## Enabling it

- **GUI:** enable the HTTP API in the Automation tab (default `127.0.0.1:7373`, optional token).
- **Headless:** run `python run_owrxremote.py --headless`. The API is always enabled in headless mode (and never imports PySide6).

Base URL: `http://127.0.0.1:7373/api/v1`

## Conventions

- Request and response bodies are JSON (except `/audio/clip` and `/audio/stream`, which return `audio/wav`).
- **POST requests must send `Content-Type: application/json`**, even with an empty body (`{}`).
- Every JSON response has `"ok": true` or `"ok": false`. Errors carry `{"ok": false, "error": {"code": "...", "message": "..."}}`.
- Frequencies are in Hz (`freq_hz`). `/tune` and `/decoders/start` also accept `freq_khz`.
- Numbers must be finite; `NaN` and infinity are rejected before mutating state.
- Endpoints from the shared 4-client API that are not applicable to OpenWebRX+ Desktop Client (local FLDIGI data modem, FLAMP, local SoapySDR device/gain control) return HTTP **`501 Not Implemented`** with `error.code = "not_implemented"`.

| HTTP | `error.code` | When |
|---|---|---|
| 400 | `bad_request`, `bad_json` | missing/invalid parameter, non-finite number, or malformed JSON |
| 401 | `unauthorized` | a token is configured and missing or wrong |
| 403 | `forbidden_host` | `Host` header is not loopback (or configured bind host) |
| 404 / 405 | `not_found`, `method_not_allowed` | unknown path, wrong HTTP method, or CORS `OPTIONS` |
| 408 | `timeout` | request read timed out |
| 409 | `conflict` | recording already active, or max audio streams (4) reached |
| 413 / 415 | `too_large`, `unsupported_media_type` | body > 64 KiB, or `Content-Type` is not `application/json` |
| 500 | `io_error`, `internal_error` | file I/O failure or unexpected error |
| 501 | `not_implemented` | feature from another desktop client not implemented here |
| 502 / 503 / 504 | `connect_failed`, `busy`, `timeout` | `/connect` outcomes when called with `wait` |

## Security

- Binds to `127.0.0.1` by default. Non-loopback binds require a token.
- When a token is configured, send `Authorization: Bearer <token>` or `X-Api-Token: <token>`.
- `Host` header is validated against loopback (or the configured bind host) to block DNS rebinding.
- CORS (`OPTIONS`) is always rejected (`405`).
- `magic_key` / `password` is never logged and never returned by `/status`.

---

## Endpoints

### `GET /api/v1` — Server Info & Capabilities

```json
{
  "ok": true,
  "api": "openwebrx-remote",
  "api_version": 1,
  "app_version": "0.1.0",
  "endpoints": ["GET /api/v1", "..."],
  "capabilities": {
    "connect": true, "devices": false, "profiles": true, "bookmarks": true,
    "tune": true, "gain": false, "record": true,
    "data": false, "flamp": false,
    "decoders": true, "dv": true, "dsp": true,
    "audio": true, "audio_clip": true, "audio_stream": true, "tx": false
  },
  "data_modes": [],
  "decoders": ["aprs", "acars", "vdl2", "meshtastic", "meshcore"],
  "dv_modes": ["DMR", "YSF", "DSTAR", "M17", "HDR"]
}
```

### `GET /api/v1/status`

Returns connection state (`idle`, `connecting`, `connected`, `reconnecting`, `busy`, `failed`), `connected`, `server`, `last_error`, `tune`, `smeter_db` / `s_meter_dbm` / `s_meter`, `center_freq`, `samp_rate`, `profile_count`, `mode_count`, `profiles`, `modes`, `dv_metadata`, `dv_slots`, `dv`, `decoders`, `dsp`, `recording`, `audio_output`, `audio` (`{"output", "muted"}`), plus `session: null`, `data: null`, `flamp: null` for cross-client compatibility.

Pass `?compact=true` to omit the full `profiles` and `modes` arrays for lightweight polling (retaining `profile_count` and `mode_count`).

### `POST /api/v1/connect`

Connect to an OpenWebRX+ receiver by server name/address:

| Field | Type | Default | Meaning |
|---|---|---|---|
| `server` | string | **required** | `host`, `host:port`, `http(s)://...`, or `ws(s)://...` (default port 8073, or 443 with TLS) |
| `magic_key` | string | `""` | Optional OpenWebRX+ profile/tuning key |
| `password` | string | `""` | KiwiSDR-compatible alias for `magic_key` |
| `tls` | boolean | `false` | Force TLS (`https://` / `wss://` in `server` also enables TLS) |
| `wait` | number | `0` | Seconds (0–60) to wait for a definite outcome (`200`, `502`, `503`, `504`; `202` when `0`). When `wait > 0`, also waits briefly (up to 1.5 s within the remaining budget) for initial `config` and `profiles` to arrive. |

### `POST /api/v1/disconnect`

Disconnects and closes any running recording. Returns `was_connected`, `recording_stopped`, and `status`.

### `GET /api/v1/profiles` & `POST /api/v1/profiles`

- **`GET /api/v1/profiles`** returns `{"ok": true, "active_profile_id": "...", "profiles": [...]}`.
- **`POST /api/v1/profiles`** (alias **`POST /api/v1/profile/select`**) switches SDR profiles. Accepts `profile_id`, `id`, `profile`, or `name` (matches exact ID, exact display name case-insensitively, or unambiguous suffix after `|`), plus optional `wait` (`0`–`30` seconds) to wait for the new profile's `center_freq` config to arrive before returning.

### `GET /api/v1/bookmarks`

Returns server-advertised bookmarks (`name`, `freq_hz`, `modulation`, `decoder`, `source`).

### `POST /api/v1/tune`

Any combination of:
- `freq_hz` or `freq_khz` (not both)
- `mode`: `AM`, `SAM`, `LSB`, `USB`, `CW`, `NFM`, `WFM`, `BCFM`, `HDR`, `DMR`, `YSF`, `DSTAR`, `M17` (plus Hamlib/Kiwi aliases `FM`, `FMN`, `AMN`, `AMW`, `PKTUSB`, `PKTLSB`, `D-STAR`, `C4FM`, etc.)
- `passband` (Hz) or explicit `low_cut` and `high_cut` (Hz)
- `squelch_level` (dB, `-150` = off)
- `profile_id`
- `dmr_filter` (`1` = TS1, `2` = TS2, `3` = both, `0` = none)
- `audio_service_id` (HD Radio program `0`–`15`, `0` = HD1)
- `secondary_mod`: `aprs` (`packet`), `acars`, `vdl2`, `meshtastic`, `meshcore`, or `""` to stop

### Server-Side Message Decoders (APRS, ACARS, VDL2, Meshtastic, MeshCore)

- **`GET /api/v1/decoders`**: lists available decoders, their default US channels, active decoder, active `mesh_channels`, and buffered message counts.
- **`POST /api/v1/decoders/start`**: `{"decoder": "aprs|acars|vdl2|meshtastic|meshcore", "freq_hz"|"freq_khz": ..., "mesh_channels": ["#test"]}`. If frequency is omitted, tunes to the decoder's primary default channel (e.g. `144.390 MHz` for APRS, `131.550 MHz` for ACARS, `136.650 MHz` for VDL2, `906.875 MHz` for Meshtastic, `910.525 MHz` for MeshCore).
- **`POST /api/v1/decoders/stop`**: stops the active message decoder.
- **`POST /api/v1/decoders/meshcore/channels`**: `{"channels": ["#test", "#mesh"]}` configures extra MeshCore hashtag channels beyond `Public`.
- **Dedicated per-decoder GET endpoints** (all support `?since=<seq>&limit=<n>`; `/decoders/meshcore` also includes `mesh_channels`):
  - `GET /api/v1/decoders/aprs`
  - `GET /api/v1/decoders/acars`
  - `GET /api/v1/decoders/vdl2`
  - `GET /api/v1/decoders/meshtastic`
  - `GET /api/v1/decoders/meshcore`
- **`GET /api/v1/packets`** (alias `GET /api/v1/packet/log`): supports `?mode=<name>&since=<seq>&limit=<n>`.
- **`POST /api/v1/packets/clear`**: `{}` clears all packets; `{"mode": "acars"}` clears one decoder's buffer.

Each packet response returns:
```json
{
  "ok": true,
  "mode": "ACARS",
  "seq": 42,
  "count": 1,
  "truncated": false,
  "entries": [
    {
      "seq": 42,
      "timestamp_utc": "2026-12-29T12:34:56Z",
      "freq_hz": 131550000,
      "mode": "ACARS",
      "source": "N12345",
      "destination": "",
      "path": "",
      "lat": null,
      "lon": null,
      "comment": "POS N30W097",
      "flight": "UAL123",
      "kind": ""
    }
  ]
}
```

### Digital Voice Metadata (DMR, YSF, D-Star, M17, HDR/RDS)

- **`GET /api/v1/dv`** (alias `GET /api/v1/dv/metadata`): returns live DV metadata, active DMR timeslots (`"1"` and `"2"`), `dmr_filter`, `audio_service_id`, `supported_modes`, and current `seq`.
- **`GET /api/v1/dv/log`**: deduplicated QSO history. Supports `?protocol=DMR|YSF|DSTAR|M17|HDR|RDS&since=<seq>&limit=<n>`.
- **`POST /api/v1/dv/clear`**: clears the DV QSO log.

### Receive DSP (`GET` / `POST /api/v1/dsp`)

| Field | Type | Scope |
|---|---|---|
| `bandpass_enabled` | boolean | Local SciPy audio bandpass filter |
| `bandpass_center` | number | Bandpass center frequency (Hz) |
| `bandpass_width` | number | Bandpass width (Hz) |
| `notch_enabled` | boolean | Local SciPy manual audio notch |
| `notch_center` | number | Notch center frequency (Hz) |
| `notch_width` | number | Notch width (Hz) |
| `nr` | boolean | OpenWebRX+ server Noise Reduction |
| `nr_threshold` | integer | OpenWebRX+ server NR threshold (dB) |

Passing Kiwi/Icom hardware-only fields (`auto_notch`, `nb`, `nb_gate_us`, `nb_threshold`, `manual_notch`) returns `501 not_implemented`.

### Audio Control, Clip & Live Stream

- **`POST /api/v1/audio`**: `{"mute": true|false}` mutes/unmutes local speaker output without interrupting WAV recording, clips, or live streams.
- **`GET /api/v1/audio/clip`**: returns mono 16-bit PCM `audio/wav`. Query params: `seconds` (`0.5`–`60`, default `10`), `source` (`recent` from 60 s ring buffer or `live`, default `recent`), `raw` (`true|false`, default `false`), `rate` (`8000`, `16000`, `24000`, `48000`, default `48000`).
- **`GET /api/v1/audio/stream`**: continuous mono 16-bit PCM `audio/wav` stream (`?raw=false&rate=48000`, up to 4 concurrent clients).

### Recording

- **`POST /api/v1/record/start`**: `path`, `dir`, `name` (placeholders `{date}`, `{time}`, `{freq_khz}`, `{mode}`, `{server}`), `max_seconds`. Records 16-bit WAV.
- **`POST /api/v1/record/stop`**: returns `was_recording`, `recording`, and `recording_stopped`.

### Not Implemented (`501 not_implemented`)

The following endpoints from the shared 4-client API are present and explicitly return HTTP `501` with `error.code = "not_implemented"`:
- `POST /api/v1/data/start`, `POST /api/v1/data/stop`, `POST /api/v1/data/squelch`, `GET /api/v1/data/text`
- `POST /api/v1/flamp/configure`, `POST /api/v1/flamp/clear`
- `GET /api/v1/devices`, `POST /api/v1/gain`

---

## Command-Line Client (`ctl`)

```bash
python run_owrxremote.py ctl info
python run_owrxremote.py ctl connect sdr.example.com:8073 --wait 10
python run_owrxremote.py ctl profiles
python run_owrxremote.py ctl profile "2m"
python run_owrxremote.py ctl tune --mhz 146.52 --mode NFM --squelch -65
python run_owrxremote.py ctl decoder-start acars
python run_owrxremote.py ctl acars --since 0
python run_owrxremote.py ctl vdl2 --since 0
python run_owrxremote.py ctl aprs --since 0
python run_owrxremote.py ctl meshtastic --since 0
python run_owrxremote.py ctl meshcore --since 0
python run_owrxremote.py ctl dv
python run_owrxremote.py ctl dv-log --protocol DMR
python run_owrxremote.py ctl dsp --nr on --nr-threshold -5
python run_owrxremote.py ctl audio --mute
python run_owrxremote.py ctl audio-clip --seconds 15 --rate 16000 --out clip.wav
python run_owrxremote.py ctl record-start --name "{date}_net" --max-seconds 3600
python run_owrxremote.py ctl record-stop
python run_owrxremote.py ctl disconnect
```
