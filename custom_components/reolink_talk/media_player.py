from __future__ import annotations

import asyncio
import logging
import os

from homeassistant.components.media_player import MediaPlayerEntity
from homeassistant.components.media_player.const import (
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import baichuan_adapter as adapter
from .const import CONF_CHANNEL, CONF_REOLINK_ENTRY_IDS, DEFAULT_CHANNEL, DOMAIN
from .talk import (
    TalkAbility,
    fetch_bytes,
    ffmpeg_to_pcm_s16le,
    ima_adpcm_encode_dvi_blocks,
    stream_adpcm,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    reolink_entry_ids: list[str] = entry.options.get(CONF_REOLINK_ENTRY_IDS, [])
    if not reolink_entry_ids:
        reolink_entry_ids = [e.entry_id for e in hass.config_entries.async_entries("reolink")]
    channel: int = int(entry.options.get(CONF_CHANNEL, DEFAULT_CHANNEL))

    entities: list[ReolinkTalkPlayer] = []
    for reolink_entry_id in reolink_entry_ids:
        re_entry = hass.config_entries.async_get_entry(reolink_entry_id)
        if re_entry is None:
            continue
        title = re_entry.title or reolink_entry_id
        entities.append(
            ReolinkTalkPlayer(hass, reolink_entry_id, channel, f"Reolink Talk {title}")
        )

    async_add_entities(entities, update_before_add=False)


class ReolinkTalkPlayer(MediaPlayerEntity):
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.BROWSE_MEDIA
        | getattr(MediaPlayerEntityFeature, "MEDIA_ANNOUNCE", 0)
    )
    _attr_media_content_type = None
    _attr_icon = "mdi:cctv"
    _attr_state = MediaPlayerState.IDLE
    _attr_device_class = "speaker"

    def __init__(
        self,
        hass: HomeAssistant,
        reolink_entry_id: str,
        channel: int,
        name: str,
    ) -> None:
        self.hass = hass
        self._reolink_entry_id = reolink_entry_id
        self._channel = channel
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}:{reolink_entry_id}:{channel}"
        self._attr_volume_level = 1.0
        self._lock = asyncio.Lock()
        self._last_ability: TalkAbility | None = None

    async def async_added_to_hass(self) -> None:
        try:
            await self._probe_ability(timeout_s=3.0)
        except Exception:
            return

    async def async_browse_media(self, media_content_type=None, media_content_id=None):
        from homeassistant.components import media_source
        return await media_source.async_browse_media(self.hass, media_content_id)

    async def async_set_volume_level(self, volume: float) -> None:
        from reolink_aio.exceptions import InvalidParameterError, NotSupportedError, ReolinkError

        volume = max(0.0, min(1.0, float(volume)))
        self._attr_volume_level = volume
        self.async_write_ha_state()

        vol_0_100 = int(round(volume * 100))
        async with self._lock:
            try:
                host = adapter.get_shared_host(self.hass, self._reolink_entry_id)
                await host.set_volume(self._channel, volume_speak=vol_0_100)
            except RuntimeError:
                pass  # official integration not ready; software volume still applies
            except (NotSupportedError, InvalidParameterError, ReolinkError):
                _LOGGER.debug(
                    "Camera does not support volume_speak control (%s); using software volume only",
                    self.entity_id,
                )

    async def async_play_media(self, media_type: str, media_id: str, **kwargs) -> None:
        async with self._lock:
            try:
                self._attr_state = MediaPlayerState.PLAYING
                self.async_write_ha_state()
                media_bytes = await self._resolve_media_bytes(media_type, media_id)
                await self._play_bytes(media_bytes)
            except Exception:
                _LOGGER.exception("play_media failed for %s (media_id=%s)", self.entity_id, media_id)
                raise
            finally:
                self._attr_state = MediaPlayerState.IDLE
                self.async_write_ha_state()

    async def _resolve_media_bytes(self, media_type: str, media_id: str) -> bytes:
        from homeassistant.components.media_player import async_process_play_media_url
        from homeassistant.components.media_source import async_resolve_media

        local_prefix = "media-source://media_source/local/"
        if media_id.startswith(local_prefix):
            rest = media_id[len(local_prefix):].lstrip("/")
            parts = rest.split("/", 1)
            if len(parts) == 1:
                dir_id, rel_path = "media", parts[0]
            else:
                dir_id, rel_path = parts[0], parts[1]

            base_dir = None
            try:
                base_dir = self.hass.config.media_dirs.get(dir_id)
            except Exception:
                base_dir = None

            if not base_dir and dir_id == "media":
                base_dir = "/config/media"

            if not base_dir:
                raise ValueError(f"Unknown local media dir_id={dir_id!r} in {media_id!r}")

            base_dir = os.path.abspath(str(base_dir))
            abs_path = os.path.abspath(os.path.join(base_dir, rel_path))
            if not abs_path.startswith(base_dir + os.sep) and abs_path != base_dir:
                raise ValueError("Invalid media path")

            def _read() -> bytes:
                with open(abs_path, "rb") as f:
                    return f.read()

            return await self.hass.async_add_executor_job(_read)

        if media_id.startswith("media-source://"):
            resolved = await async_resolve_media(self.hass, media_id, media_type)
            media_url = resolved.url
        else:
            media_url = media_id

        media_url = async_process_play_media_url(self.hass, media_url)
        return await fetch_bytes(self.hass, media_url)

    async def _play_bytes(self, media_bytes: bytes) -> None:
        host = adapter.get_shared_host(self.hass, self._reolink_entry_id)
        bc = host.baichuan

        ability = self._last_ability or await adapter.get_talk_ability(bc, self._channel)
        if ability.audio_type.lower() != "adpcm":
            raise RuntimeError(f"Unsupported Reolink talk audioType={ability.audio_type}")
        self._last_ability = ability

        full_block_size = (int(ability.length_per_encoder) // 2) + 4
        pcm = await ffmpeg_to_pcm_s16le(
            media_bytes,
            sample_rate=ability.sample_rate,
            volume=float(self._attr_volume_level or 1.0),
        )
        adpcm_bytes = ima_adpcm_encode_dvi_blocks(pcm, full_block_size=full_block_size)

        await adapter.start_talk_session(bc, self._channel, ability)
        try:
            await stream_adpcm(bc, self._channel, adpcm_bytes, ability, full_block_size)
        finally:
            await adapter.stop_talk_session(bc, self._channel)

    async def _probe_ability(self, *, timeout_s: float = 5.0) -> TalkAbility | None:
        if self._last_ability is not None:
            return self._last_ability

        try:
            host = adapter.get_shared_host(self.hass, self._reolink_entry_id)
        except RuntimeError:
            return None

        bc = host.baichuan
        try:
            async with asyncio.timeout(timeout_s):
                ability = await adapter.get_talk_ability(bc, self._channel)
            self._last_ability = ability
            if ability.audio_type.lower() != "adpcm":
                self._attr_available = False
                self.async_write_ha_state()
            return ability
        except Exception:
            return None
