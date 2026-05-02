# Reolink Talk — Implementation Brief for Opus

## Goal

Build a working Home Assistant custom integration that lets Reolink IP cameras act as
**speaker targets** — accepting any audio (TTS, MP3, WAV, media source URLs) via the
standard `media_player.play_media` service call and playing it through the camera's
built-in speaker.

The integration must be:
- Installable via HACS (custom repository)
- Configurable via the HA UI (no YAML)
- Compatible with HA 2024.x+ (Python 3.12, current `reolink_aio`)
- Robust enough to survive `reolink_aio` library updates without breaking

---

## Context

### What already exists

The official `reolink` integration (bundled with HA) handles device discovery,
credentials, and all standard camera functions (streams, motion events, sirens, etc.).
It uses the `reolink_aio` Python library internally.

`reolink_aio` ships a `Baichuan` class that manages the proprietary Reolink binary
TCP protocol (port 9000). This is how two-way audio works on Reolink cameras — not
HTTP, not RTSP backchannel, but a proprietary binary framing protocol called Baichuan.

### The repository under development

GitHub: `https://github.com/Timeteo/reolink_talk`  
Domain: `reolink_talk`  
Directory: `custom_components/reolink_talk/`

This started as a weekend vibe-code project by a different author. HACS installation
has been fixed (removed `zip_release: true`). The Python code structure is reasonable
but the audio-send path has stability issues described below.

---

## How Reolink Two-Way Audio Works (Protocol)

All of this happens over a persistent TCP connection to the camera on port 9000
(the Baichuan port). The sequence for a single speak operation is:

1. **Login** — authenticate on the Baichuan connection (cmd handshake)
2. **Get TalkAbility** (cmd 10) — camera returns XML describing:
   - `audioType`: almost always `"adpcm"` (IMA/DVI ADPCM)
   - `sampleRate`: typically `8000` or `16000`
   - `samplePrecision`: `16` (bits)
   - `lengthPerEncoder`: typically `1024` — controls ADPCM block sizing
   - `duplex`: `"FDX"` (full-duplex) or `"HDX"`
   - `audioStreamMode`: `"mixAudioStream"` or `"followVideoStream"`
3. **Send TalkConfig** (cmd 201) — XML echo of TalkAbility settings back to camera
   to start a talk session. Some firmwares return 400/422 if a session is already
   open; must stop (cmd 11) and retry.
4. **Stream ADPCM audio** (cmd 202) — binary packets, each containing one or more
   DVI-4 ADPCM blocks wrapped in a "BcMedia" header. Must be paced to real-time
   (sleep between sends proportional to playback duration).
5. **Stop talk** (cmd 11) — close the talk session.

### ADPCM encoding specifics

The camera expects **DVI-4 block format**, not standard WAV ADPCM:
- Block header: `i16 LE predictor | u8 step_index | u8 reserved(0)`
- Block payload: packed 4-bit IMA ADPCM nibbles
- `full_block_size = (lengthPerEncoder // 2) + 4`

Each cmd 202 packet wraps 1–4 ADPCM blocks in a "BcMedia" framing header:
```
u32 LE  0x62773130        # magic
u16 LE  payload_len       # len(block) + 4
u16 LE  payload_len       # repeated
u16 LE  0x0100            # type marker
u16 LE  block_size        # (len(block) - 4) // 2
<block bytes>
<padding to 8-byte alignment>
```

The Baichuan TCP packet for cmd 202 itself has a 24-byte header:
```
4 bytes  HEADER_MAGIC ("2DA87C4E" as hex → bytes)
4 bytes  cmd_id (202, LE)
4 bytes  mess_len = len(enc_extension_xml) + len(binary_payload)
1 byte   ch_id = channel + 1
3 bytes  mess_id (monotonic counter)
4 bytes  message_class (0x00001464)
4 bytes  payload_offset = len(enc_extension_xml)
<enc_extension_xml>
<binary_payload — NOT encrypted>
```

The Extension XML (encrypted with AES session key) tells the camera this is a
binary-data packet on a specific channel:
```xml
<?xml version="1.0" encoding="UTF-8" ?>
<Extension version="1.1">
  <binaryData>1</binaryData>
  <channelId>{channel}</channelId>
</Extension>
```

### Key reference: neolink

The Rust project **neolink** (`github.com/thirtythreeforty/neolink`) reverse-engineered
this protocol and has a working `talk` command. The current codebase's comments
reference neolink extensively. It is the authoritative reverse-engineering source
for the binary framing details.

---

## Current Codebase — What Works, What Doesn't

### File structure

```
custom_components/reolink_talk/
├── __init__.py          # entry setup, legacy entity cleanup service
├── config_flow.py       # one-click UI config; options flow to pick cameras/channel
├── const.py             # DOMAIN, config key constants
├── manifest.json        # HA integration manifest
├── media_player.py      # MediaPlayerEntity; play_media, browse_media, volume
├── services.yaml        # cleanup_old_webrtc_entities service description
└── talk.py              # all protocol/encoding logic
```

### What works well

- **HA integration scaffolding** — `__init__.py`, `config_flow.py`, `const.py` are
  clean and correct. Config flow correctly detects existing Reolink entries and
  piggybacks on their credentials.
- **Media resolution** — `_resolve_media_bytes` in `media_player.py` handles local
  media sources, HA media-source URIs, TTS URLs, and signs internal HA URLs.
- **ADPCM encoder** — `ima_adpcm_encode_dvi_blocks` in `talk.py` is a correct pure
  Python IMA ADPCM encoder producing DVI-4 block format.
- **BcMedia packet framing** — `bcmedia_adpcm_packet` is correct per neolink's spec.
- **TalkAbility XML parsing** — `parse_talk_ability` is robust.
- **TalkConfig XML building** — `build_talk_config_variants` tries multiple XML
  shapes to handle firmware quirks.
- **Audio transcoding** — `ffmpeg_to_pcm_s16le` uses ffmpeg (available in HA) to
  decode any input format to raw PCM.
- **Volume control** — both software (ffmpeg `-af volume=`) and hardware
  (`host.set_volume`) with graceful fallback.
- **Media browser** — exposes HA's media source tree so TTS providers appear in
  the UI media picker.

### The core problem: private reolink_aio internals

`send_talk_binary` in `talk.py` (lines 533–650) must construct and send a raw
Baichuan TCP packet because `reolink_aio` has no public API for sending binary audio.
To do this it reaches into private internals:

| Attribute accessed | Purpose |
|---|---|
| `bc._logged_in` | Check auth state |
| `bc._mess_id` | Monotonic message counter |
| `bc._aes_encrypt(data)` | AES-encrypt the Extension XML |
| `bc._connect_if_needed()` | Ensure TCP socket is open |
| `bc._mutex` | Serialize socket writes |
| `bc._transport` | Raw asyncio transport for `.write()` |
| `bc._protocol` | Protocol object for response futures |
| `bc._loop` | Event loop reference |
| `proto.receive_futures` | Dict of pending response futures |
| `bc_util.HEADER_MAGIC` | `"2DA87C4E"` |
| `bc_util.EncType.AES / .BC` | Encryption type enum |
| `bc_util.encrypt_baichuan()` | BC-mode encryption |
| `xmls.XML_HEADER` | `<?xml version="1.0" encoding="UTF-8" ?>` |

These are undocumented and have already shifted between `reolink_aio` minor versions.
They will break again. This is the only part of the codebase that needs to be
redesigned for reliability.

### Secondary issues

- `_probe_ability` opens a second, separate `Host` connection per call, while
  `_play_bytes` opens yet another. This creates 2–3 concurrent Baichuan TCP
  connections to the camera per play call, which is wasteful and could confuse
  some firmware.
- `OLD_WEBRTC_ENTITY_IDS` in `__init__.py` contains hardcoded entity IDs specific
  to the original author's cameras. These should be removed or made user-configurable.
- `manifest.json` has `"codeowners": []` — should include the repo owner.

---

## Desired Outcomes (Priority Order)

1. **HACS install succeeds** — already fixed. ✓
2. **HA loads the integration** — already works. ✓
3. **Config flow works** — one-click setup detecting Reolink cameras. Already works. ✓
4. **`play_media` actually plays audio on the camera speaker** — this is the hard
   part. The binary send path needs to be robust across `reolink_aio` versions.
5. **TTS → camera works** — e.g. `tts.google_translate_say` → `media_player.reolink_talk_*`.
6. **Volume slider works** — already works via `host.set_volume` with software fallback. ✓

---

## Constraints and Environment

- **reolink_aio** is not a standalone install — it is bundled with the official HA
  `reolink` integration and its version is controlled by HA core. Cannot pin it.
- **ffmpeg** is available in all standard HA installs (used by the ffmpeg integration).
- **No extra PyPI packages** — `requirements: []` in manifest.json. Everything must
  use what HA already provides.
- **Python 3.12** — HA 2024+ requires it. `asyncio.timeout()` is fine.
- **Single instance** — one config entry drives all discovered Reolink cameras.

---

## Approaches to Consider

### Option A: Reflect into reolink_aio with version guards
Keep the current approach but add introspection: check which attributes/methods
exist at runtime and branch accordingly. Add a compatibility shim that degrades
gracefully when internals change. Risk: ongoing maintenance burden.

### Option B: Direct raw TCP socket (bypass reolink_aio entirely for audio)
Open a plain `asyncio` TCP connection to port 9000, implement just enough of the
Baichuan login handshake to authenticate, then run the talk sequence
(cmd 10 → 201 → 202 → 11). This avoids all reolink_aio internals for the audio
path. The Baichuan login is documented in neolink and in reolink_aio source.
Risk: duplicating the auth/encryption logic (AES key exchange).

### Option C: Leverage reolink_aio's existing Host object more carefully
The official reolink integration stores its `Host` object in `hass.data`. If we
can retrieve that shared `Host` instance (avoiding a second login), we get a stable
authenticated `Baichuan` object. We still need to send raw bytes, but we avoid
the double-connection problem and the auth. The raw send could use a versioned
adapter pattern.

### Option D: Check if reolink_aio has gained a public talk API
As of reolink_aio ~0.10–0.11, there may be `baichuan.send_talk()` or similar.
If so, use it. If not, fall back to Option B or C.

### Option E: RTSP backchannel
Some Reolink cameras support RTSP two-way audio via SDP `a=sendrecv`. This would
use a completely different stack (aiohttp + RTSP) and avoid Baichuan entirely, but
camera support is inconsistent and latency is higher.

---

## Key Files (full source in repo)

All files are at `custom_components/reolink_talk/` within the repo. The most
relevant for the audio path are `talk.py` (all protocol/encoding) and
`media_player.py` (entity, `_play_bytes`, `_probe_ability`).

The neolink reference implementation for talk is at:
`src/bcprotocol/` and `src/talk.rs` in the neolink GitHub repo.

---

## What "Done" Looks Like

1. A user with the official Reolink integration installed adds this custom repo to
   HACS, installs it, and clicks "Add Integration" → "Reolink Talk".
2. HA shows a `media_player.reolink_talk_<camera_name>` entity for each camera.
3. Calling `media_player.play_media` with an MP3 URL (or a TTS provider) causes
   the camera speaker to play the audio within ~1–2 seconds.
4. The integration survives HA updates (including `reolink_aio` version bumps)
   without breaking.
5. Logs show no errors during normal operation.
