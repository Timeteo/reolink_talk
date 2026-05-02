"""Adapter isolating all reolink_aio private-API access.

When reolink_aio renames internals, only this file needs to be updated.
All other files in this integration use functions exported from here.

Private symbols accessed (as of reolink_aio ~0.11.x):
  Baichuan: _mutex, _transport, _protocol, _logged_in, _mess_id, _loop,
            _aes_encrypt(), _connect_if_needed()
  BaichuanTcpClientProtocol: receive_futures
  baichuan.xmls: XML_HEADER
  Wire constants reproduced locally (not imported from private util module).
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from .talk import TalkAbility

_LOGGER = logging.getLogger(__name__)

# reolink_aio private attribute/method names.
# Update only these strings when the library renames them.
_ATTR_MUTEX = "_mutex"
_ATTR_TRANSPORT = "_transport"
_ATTR_PROTOCOL = "_protocol"
_ATTR_LOGGED_IN = "_logged_in"
_ATTR_MESS_ID = "_mess_id"
_ATTR_LOOP = "_loop"
_METHOD_AES_ENCRYPT = "_aes_encrypt"
_METHOD_CONNECT = "_connect_if_needed"

# Baichuan wire-format constants (from reolink_aio.baichuan.util — reproduced
# here so we never need to import the private util module at runtime).
_HEADER_MAGIC_HEX = "f0debc0a"
_STATUS_AND_CLASS_HEX = "00001464"  # status_code=0x0000, message_class=0x1464


# ---------------------------------------------------------------------------
# Host lookup
# ---------------------------------------------------------------------------

def get_shared_host(hass: HomeAssistant, reolink_entry_id: str):
    """Return the reolink_aio Host for an official Reolink config entry.

    Raises RuntimeError with a clear message if the entry is missing,
    not loaded, or hasn't finished initializing yet.
    """
    config_entry: ConfigEntry | None = hass.config_entries.async_get_entry(reolink_entry_id)
    if config_entry is None:
        raise RuntimeError(
            f"Reolink Talk: config entry '{reolink_entry_id}' not found. "
            "Is the official Reolink integration installed?"
        )
    if config_entry.state != ConfigEntryState.LOADED:
        raise RuntimeError(
            f"Reolink Talk: config entry '{reolink_entry_id}' is not loaded "
            f"(state={config_entry.state}). The official Reolink integration "
            "may still be starting up."
        )
    runtime_data = getattr(config_entry, "runtime_data", None)
    if runtime_data is None:
        raise RuntimeError(
            f"Reolink Talk: config entry '{reolink_entry_id}' has no runtime_data. "
            "The official Reolink integration has not finished setting up."
        )
    # config_entry.runtime_data → ReolinkData
    # .host                     → ReolinkHost (homeassistant/components/reolink/host.py)
    # .host.api                 → reolink_aio.api.Host  (public @property)
    return runtime_data.host.api


# ---------------------------------------------------------------------------
# Public-API wrappers — no private internals required
# ---------------------------------------------------------------------------

async def get_talk_ability(bc, channel: int) -> TalkAbility:
    """Fetch TalkAbility via cmd 10 using the public bc.send() API."""
    from .talk import parse_talk_ability
    raw = await bc.send(cmd_id=10, channel=channel)
    return parse_talk_ability(raw)


async def start_talk_session(bc, channel: int, ability: TalkAbility) -> None:
    """Send TalkConfig (cmd 201) with doorbell-friendly stop+retry logic.

    Doorbells commonly hold an audio session open during/after a ring event.
    On 4xx/409/422 response: stop any open session, sleep 250 ms, retry once.
    Logs at INFO when the retry path is taken so users can diagnose timing.
    """
    from .talk import build_talk_config_variants
    from reolink_aio.baichuan.util import EncType
    from reolink_aio.exceptions import ApiError

    variants = build_talk_config_variants(channel, ability)

    async def _stop_best_effort() -> None:
        for enc in (EncType.AES, EncType.BC):
            try:
                await bc.send(cmd_id=11, channel=channel, enc_type=enc)
            except Exception:
                pass
        await asyncio.sleep(0.25)

    last_err: Exception | None = None

    # First pass: try all XML variants with both AES and BC encryption.
    for xml_variant in variants:
        for enc in (EncType.AES, EncType.BC):
            try:
                await bc.send(cmd_id=201, channel=channel, body=xml_variant, enc_type=enc)
                return
            except ApiError as err:
                rsp = getattr(err, "rspCode", None)
                if rsp in (400, 409, 422):
                    last_err = err
                    continue
                raise

    # All variants rejected — stop any open session and retry once.
    _LOGGER.info(
        "Reolink Talk: TalkConfig rejected on ch=%s (rspCode=%s) — "
        "stopping existing session and retrying once",
        channel,
        getattr(last_err, "rspCode", None),
    )
    await _stop_best_effort()

    for xml_variant in variants:
        for enc in (EncType.AES, EncType.BC):
            try:
                await bc.send(cmd_id=201, channel=channel, body=xml_variant, enc_type=enc)
                return
            except ApiError as err:
                rsp = getattr(err, "rspCode", None)
                if rsp in (400, 409, 422):
                    last_err = err
                    continue
                raise

    raise RuntimeError(
        f"Reolink Talk: TalkConfig rejected after stop/retry for ch={channel}"
    ) from last_err


async def stop_talk_session(bc, channel: int) -> None:
    """Send stop-talk cmd 11 (public bc.send API). Best-effort."""
    try:
        await bc.send(cmd_id=11, channel=channel)
    except Exception as err:
        _LOGGER.debug("Reolink Talk: stop_talk_session ch=%s (ignored): %s", channel, err)


# ---------------------------------------------------------------------------
# Private-API wrapper — the ONLY function that touches bc._*
# ---------------------------------------------------------------------------

async def send_talk_audio(bc, channel: int, bcmedia_packet: bytes) -> None:
    """Send one BcMedia ADPCM packet via cmd 202.

    This is the ONLY function in this integration that accesses reolink_aio
    private internals. bc.send() cannot be used for cmd 202 because the camera
    expects the Extension XML AES-encrypted, followed by a raw (unencrypted)
    binary ADPCM payload — a layout the public API does not support.
    """
    from reolink_aio.baichuan import xmls

    logged_in = getattr(bc, _ATTR_LOGGED_IN, False)
    if not logged_in:
        await bc.login()

    connect_fn = getattr(bc, _METHOD_CONNECT, None)
    if connect_fn is None:
        raise RuntimeError(
            f"reolink_aio Baichuan.{_METHOD_CONNECT} not found — "
            "update _METHOD_CONNECT in baichuan_adapter.py"
        )
    await connect_fn()

    mutex = getattr(bc, _ATTR_MUTEX, None)
    transport = getattr(bc, _ATTR_TRANSPORT, None)
    protocol = getattr(bc, _ATTR_PROTOCOL, None)
    loop = getattr(bc, _ATTR_LOOP, None) or asyncio.get_event_loop()
    aes_encrypt = getattr(bc, _METHOD_AES_ENCRYPT, None)

    if transport is None or mutex is None:
        raise RuntimeError("Reolink Talk: Baichuan transport unavailable — camera may be offline")
    if aes_encrypt is None:
        raise RuntimeError(
            f"reolink_aio Baichuan.{_METHOD_AES_ENCRYPT} not found — "
            "update _METHOD_AES_ENCRYPT in baichuan_adapter.py"
        )

    # Build packet: 24-byte header + AES(ext XML) + raw binary payload.
    ch_id = channel + 1
    mess_id_val = (getattr(bc, _ATTR_MESS_ID, 0) + 1) % 16777216
    setattr(bc, _ATTR_MESS_ID, mess_id_val)
    mess_id_bytes = ch_id.to_bytes(1, "little") + mess_id_val.to_bytes(3, "little")
    full_mess_id = int.from_bytes(mess_id_bytes, "little")

    ext_xml = (
        xmls.XML_HEADER
        + '<Extension version="1.1">\n'
        + "<binaryData>1</binaryData>\n"
        + f"<channelId>{channel}</channelId>\n"
        + "</Extension>\n"
    )
    enc_ext = aes_encrypt(ext_xml.encode("utf8"))
    payload_offset = len(enc_ext)
    mess_len = payload_offset + len(bcmedia_packet)

    header = (
        bytes.fromhex(_HEADER_MAGIC_HEX)
        + (202).to_bytes(4, "little")
        + mess_len.to_bytes(4, "little")
        + mess_id_bytes
        + bytes.fromhex(_STATUS_AND_CLASS_HEX)
        + payload_offset.to_bytes(4, "little")
    )
    packet = header + enc_ext + bcmedia_packet

    if protocol is None:
        # No protocol object — write without awaiting ack.
        async with mutex:
            transport.write(packet)
        return

    # Register response future before writing to avoid a receive-before-register race.
    response_future: asyncio.Future = loop.create_future()
    protocol.receive_futures.setdefault(202, {})[full_mess_id] = response_future
    try:
        async with asyncio.timeout(5.0):
            async with mutex:
                transport.write(packet)
            await response_future
    except asyncio.TimeoutError:
        _LOGGER.debug("Reolink Talk: cmd 202 ack timeout on ch=%s (continuing)", channel)
    finally:
        if not response_future.done():
            response_future.cancel()
        futs = protocol.receive_futures.get(202, {})
        futs.pop(full_mess_id, None)
        if not futs:
            protocol.receive_futures.pop(202, None)
