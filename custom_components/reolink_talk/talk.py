from __future__ import annotations

import asyncio
import logging
import shutil
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlparse

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import get_url

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class TalkAbility:
    duplex: str
    audio_stream_mode: str
    audio_type: str
    priority: int | None
    sample_rate: int
    sample_precision: int
    length_per_encoder: int
    sound_track: str


def _first_text(root: ET.Element, path: str) -> str | None:
    el = root.find(path)
    if el is None or el.text is None:
        return None
    return el.text.strip()

def _all_texts(root: ET.Element, path: str) -> list[str]:
    out: list[str] = []
    for el in root.findall(path):
        if el is None or el.text is None:
            continue
        t = el.text.strip()
        if t:
            out.append(t)
    return out


def parse_talk_ability(xml: str) -> TalkAbility:
    root = ET.fromstring(xml)
    ta = root.find(".//TalkAbility")
    if ta is None:
        raise ValueError("TalkAbility not found in response")

    duplex_list = _all_texts(ta, ".//duplexList/duplex")
    stream_mode_list = _all_texts(ta, ".//audioStreamModeList/audioStreamMode")

    duplex = _first_text(ta, ".//duplex") or ""
    if "FDX" in duplex_list:
        duplex = "FDX"
    if not duplex:
        duplex = duplex_list[0] if duplex_list else "FDX"

    audio_stream_mode = _first_text(ta, ".//audioStreamMode") or ""
    if "mixAudioStream" in stream_mode_list:
        audio_stream_mode = "mixAudioStream"
    if not audio_stream_mode:
        audio_stream_mode = stream_mode_list[0] if stream_mode_list else "followVideoStream"

    ac = ta.find(".//audioConfig")
    if ac is None:
        raise ValueError("audioConfig not found in TalkAbility")

    audio_type = _first_text(ac, ".//audioType") or "adpcm"
    prio_txt = _first_text(ac, ".//priority")
    priority = int(prio_txt) if prio_txt and prio_txt.isdigit() else None
    sample_rate = int(_first_text(ac, ".//sampleRate") or "16000")
    sample_precision = int(_first_text(ac, ".//samplePrecision") or "16")
    length_per_encoder = int(_first_text(ac, ".//lengthPerEncoder") or "1024")
    sound_track = _first_text(ac, ".//soundTrack") or "mono"

    return TalkAbility(
        duplex=duplex,
        audio_stream_mode=audio_stream_mode,
        audio_type=audio_type,
        priority=priority,
        sample_rate=sample_rate,
        sample_precision=sample_precision,
        length_per_encoder=length_per_encoder,
        sound_track=sound_track,
    )


def build_talk_config_xml(channel: int, ability: TalkAbility) -> str:
    prio = f"<priority>{ability.priority}</priority>\n" if ability.priority is not None else ""
    return (
        '<?xml version="1.0" encoding="UTF-8" ?>\n'
        "<body>\n"
        '<TalkConfig version="1.1">\n'
        f"<channelId>{channel}</channelId>\n"
        f"<duplex>{ability.duplex}</duplex>\n"
        f"<audioStreamMode>{ability.audio_stream_mode}</audioStreamMode>\n"
        "<audioConfig>\n"
        + prio
        + f"<audioType>{ability.audio_type}</audioType>\n"
        + f"<sampleRate>{ability.sample_rate}</sampleRate>\n"
        + f"<samplePrecision>{ability.sample_precision}</samplePrecision>\n"
        + f"<lengthPerEncoder>{ability.length_per_encoder}</lengthPerEncoder>\n"
        + f"<soundTrack>{ability.sound_track}</soundTrack>\n"
        + "</audioConfig>\n"
        + "</TalkConfig>\n"
        + "</body>\n"
    )


def build_talk_config_variants(channel: int, ability: TalkAbility) -> list[str]:
    """Return TalkConfig XML variants to handle firmware quirks."""
    full = build_talk_config_xml(channel, ability)
    variants: list[str] = [full]

    if full.lstrip().startswith("<?xml"):
        try:
            _, rest = full.split("\n", 1)
            variants.append(rest)
        except ValueError:
            pass

    start = full.find("<TalkConfig")
    end = full.rfind("</TalkConfig>")
    if start != -1 and end != -1:
        tc = full[start : end + len("</TalkConfig>")] + "\n"
        if tc not in variants:
            variants.append(tc)

    return variants


def _riff_chunks(wav: bytes):
    if len(wav) < 12 or wav[0:4] != b"RIFF" or wav[8:12] != b"WAVE":
        raise ValueError("Not a RIFF/WAVE file")
    off = 12
    while off + 8 <= len(wav):
        cid = wav[off : off + 4]
        size = int.from_bytes(wav[off + 4 : off + 8], "little")
        data_off = off + 8
        data_end = data_off + size
        truncated = data_end > len(wav)
        if truncated:
            data_end = len(wav)
        yield cid, wav[data_off:data_end]
        if truncated:
            break
        off = data_end + (size % 2)


def extract_wav_fmt_and_data(wav: bytes) -> tuple[dict, bytes]:
    fmt: dict = {}
    data: bytes | None = None
    for cid, payload in _riff_chunks(wav):
        if cid == b"fmt ":
            if len(payload) < 16:
                raise ValueError("Invalid fmt chunk")
            fmt["audio_format"] = int.from_bytes(payload[0:2], "little")
            fmt["channels"] = int.from_bytes(payload[2:4], "little")
            fmt["sample_rate"] = int.from_bytes(payload[4:8], "little")
            fmt["byte_rate"] = int.from_bytes(payload[8:12], "little")
            fmt["block_align"] = int.from_bytes(payload[12:14], "little")
            fmt["bits_per_sample"] = int.from_bytes(payload[14:16], "little")
        elif cid == b"data":
            data = payload
    if not fmt or data is None:
        raise ValueError("WAV missing fmt or data chunk")
    return fmt, data


def bcmedia_adpcm_packet(block: bytes) -> bytes:
    """Wrap one DVI-4 ADPCM block in a BcMedia header (neolink format)."""
    if len(block) < 5:
        raise ValueError("ADPCM block too small")
    payload_len = len(block) + 4
    block_size = (len(block) - 4) // 2
    header = struct.pack(
        "<IHHHH",
        0x62773130,  # MAGIC_HEADER_BCMEDIA_ADPCM
        payload_len,
        payload_len,
        0x0100,
        block_size,
    )
    pad_len = (-len(block)) % 8
    return header + block + (b"\x00" * pad_len)


def talk_binary_payload(adpcm_bytes: bytes, full_block_size: int, blocks_per_payload: int = 4) -> list[tuple[bytes, int]]:
    """Group ADPCM blocks into BcMedia payloads ready for cmd 202."""
    out: list[tuple[bytes, int]] = []
    blocks = [adpcm_bytes[i : i + full_block_size] for i in range(0, len(adpcm_bytes), full_block_size)]
    if blocks and len(blocks[-1]) != full_block_size:
        blocks = blocks[:-1]
    for i in range(0, len(blocks), blocks_per_payload):
        group = blocks[i : i + blocks_per_payload]
        payload = b"".join(bcmedia_adpcm_packet(b) for b in group)
        out.append((payload, len(group)))
    return out


async def fetch_bytes(hass: HomeAssistant, url: str) -> bytes:
    session = async_get_clientsession(hass)
    fetch_url = url
    try:
        parsed = urlparse(url)
        if url.startswith("/"):
            path_q = url
        elif parsed.scheme in ("http", "https"):
            path_q = parsed.path + (("?" + parsed.query) if parsed.query else "")
            base = get_url(hass, allow_internal=True)
            base_netloc = urlparse(base).netloc
            if parsed.netloc != base_netloc:
                path_q = ""
        else:
            path_q = ""

        if path_q:
            from homeassistant.components.http.auth import async_sign_path
            base = get_url(hass, allow_internal=True)
            signed = async_sign_path(hass, path_q)
            fetch_url = f"{base}{signed}"
    except Exception:
        pass

    async with session.get(fetch_url, allow_redirects=True) as resp:
        resp.raise_for_status()
        return await resp.read()


async def ffmpeg_to_pcm_s16le(
    input_bytes: bytes,
    *,
    sample_rate: int,
    volume: float = 1.0,
) -> bytes:
    """Decode arbitrary audio to mono 16-bit PCM (little-endian) at sample_rate."""
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0",
        "-af", f"volume={max(0.0, float(volume))}",
        "-ac", "1",
        "-ar", str(int(sample_rate)),
        "-f", "s16le",
        "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout
    out, err = await proc.communicate(input_bytes)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {err.decode('utf-8', 'ignore')}")
    return out


_IMA_INDEX_TABLE: Final[list[int]] = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]
_IMA_STEP_TABLE: Final[list[int]] = [
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41,
    45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190,
    209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
    876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499,
    2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845,
    8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385,
    24623, 27086, 29794, 32767,
]


def _ima_encode_nibble(sample: int, predictor: int, step_index: int) -> tuple[int, int, int]:
    step = _IMA_STEP_TABLE[step_index]
    diff = sample - predictor
    sign = 0
    if diff < 0:
        sign = 8
        diff = -diff

    delta = 0
    vpdiff = step >> 3
    if diff >= step:
        delta |= 4
        diff -= step
        vpdiff += step
    if diff >= (step >> 1):
        delta |= 2
        diff -= step >> 1
        vpdiff += step >> 1
    if diff >= (step >> 2):
        delta |= 1
        vpdiff += step >> 2

    if sign:
        predictor -= vpdiff
    else:
        predictor += vpdiff

    predictor = max(-32768, min(32767, predictor))
    step_index += _IMA_INDEX_TABLE[delta | sign]
    step_index = max(0, min(88, step_index))

    return (delta | sign) & 0xF, predictor, step_index


def ima_adpcm_encode_dvi_blocks(pcm_s16le: bytes, *, full_block_size: int) -> bytes:
    """Encode PCM s16le into DVI-4 ADPCM blocks (neolink block layout).

    Block layout:
      2 bytes  initial predictor (i16 LE)
      1 byte   step index
      1 byte   reserved (0)
      N bytes  packed 4-bit IMA ADPCM nibbles
    """
    if full_block_size < 8:
        raise ValueError("full_block_size too small")
    if len(pcm_s16le) % 2 != 0:
        raise ValueError("PCM length must be even (s16le)")

    payload_bytes = full_block_size - 4
    payload_samples = payload_bytes * 2

    sample_count = len(pcm_s16le) // 2
    samples = struct.unpack("<" + ("h" * sample_count), pcm_s16le) if sample_count else ()
    if not samples:
        return b""

    predictor = int(samples[0])
    step_index = 0
    pos = 1

    out = bytearray()
    while pos <= len(samples):
        block = bytearray()
        block += struct.pack("<hBB", predictor, step_index, 0)

        nibble_acc = None
        for _ in range(payload_samples):
            s = int(samples[pos]) if pos < len(samples) else 0
            pos += 1
            nib, predictor, step_index = _ima_encode_nibble(s, predictor, step_index)
            if nibble_acc is None:
                nibble_acc = nib
            else:
                block.append((nibble_acc & 0xF) | ((nib & 0xF) << 4))
                nibble_acc = None
        if nibble_acc is not None:
            block.append(nibble_acc & 0xF)

        if len(block) < full_block_size:
            block.extend(b"\x00" * (full_block_size - len(block)))
        out += block[:full_block_size]

        if pos >= len(samples):
            break

    return bytes(out)


async def stream_adpcm(
    bc,
    channel: int,
    adpcm_bytes: bytes,
    ability: TalkAbility,
    full_block_size: int,
) -> None:
    """Frame ADPCM bytes into BcMedia packets and stream with real-time pacing.

    Caller is responsible for start_talk_session / stop_talk_session.
    """
    from . import baichuan_adapter as adapter

    payloads = talk_binary_payload(adpcm_bytes, full_block_size, blocks_per_payload=4)
    for payload_bytes, blocks_in_payload in payloads:
        await adapter.send_talk_audio(bc, channel, payload_bytes)

        adpcm_len = full_block_size * blocks_in_payload
        samples_sent = (adpcm_len - 4 * blocks_in_payload) * 2 + blocks_in_payload
        play_length = samples_sent / float(ability.sample_rate)
        await asyncio.sleep(play_length)
