"""Vehicle image entity for Deepal vehicles.

Fetches the Changan CDN image directly and sniffs magic bytes rather than
relying on Home Assistant's strict ``Content-Type: image/*`` check. Falls back
to the bundled ``icon.png`` when the URL is missing, slow, or invalid.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import logging
from pathlib import Path
import time
from typing import Any

import aiohttp
from homeassistant.components.image import ImageEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import DeepalDataUpdateCoordinator
from .entity import DeepalEntity

_LOGGER = logging.getLogger(__name__)

GENERIC_ASSET = Path(__file__).parent / "icon.png"
FALLBACK_CONTENT_TYPE = "image/png"
API_IMAGE_FETCH_TIMEOUT = 20
API_IMAGE_WAIT = 7
API_IMAGE_RETRY_AFTER = 60

_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"RIFF", "image/webp"),
)


def _sniff_content_type(data: bytes) -> str | None:
    """Detect image MIME type from file magic bytes."""
    for signature, content_type in _SIGNATURES:
        if data.startswith(signature):
            return content_type
    return None


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: DeepalDataUpdateCoordinator = entry.runtime_data
    async_add_entities([DeepalVehicleImage(hass, coordinator)])


class DeepalVehicleImage(DeepalEntity, ImageEntity):
    """Renders the vehicle photo supplied by the Changan Deepal API."""

    _attr_translation_key = "vehicle_image"
    _attr_name = "Vehicle image"

    def __init__(self, hass: HomeAssistant, coordinator: DeepalDataUpdateCoordinator) -> None:
        DeepalEntity.__init__(self, coordinator, "vehicle_image")
        ImageEntity.__init__(self, hass)
        self._session = async_get_clientsession(hass)
        self._last_url: str | None = None
        self._image_bytes: bytes | None = None
        self._image_bytes_url: str | None = None
        self._fallback_bytes: bytes | None = None
        self._failed_at: float | None = None
        self._fetch_task: asyncio.Task[bytes | None] | None = None
        self._warned = False
        self._attr_image_last_updated = datetime.now(UTC)

    @property
    def _vehicle(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get("vehicle") or {}

    @property
    def _source_url(self) -> str | None:
        return self._vehicle.get("imgUrl")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._last_url = self._source_url
        if self._last_url:
            self._async_start_fetch()

    async def async_will_remove_from_hass(self) -> None:
        if self._fetch_task is not None and not self._fetch_task.done():
            self._fetch_task.cancel()
        await super().async_will_remove_from_hass()

    def _handle_coordinator_update(self) -> None:
        current_url = self._source_url
        if current_url and current_url != self._last_url:
            self._last_url = current_url
            self._failed_at = None
            self._async_start_fetch()
        super()._handle_coordinator_update()

    async def _async_fallback(self) -> bytes | None:
        if self._fallback_bytes is None:
            try:
                self._fallback_bytes = await self.hass.async_add_executor_job(GENERIC_ASSET.read_bytes)
            except OSError as err:
                _LOGGER.error("Deepal: bundled vehicle image %s is missing: %s", GENERIC_ASSET, err)
                return None
        if self._attr_content_type != FALLBACK_CONTENT_TYPE:
            self._attr_content_type = FALLBACK_CONTENT_TYPE
            self._attr_image_last_updated = datetime.now(UTC)
        return self._fallback_bytes

    def _async_start_fetch(self) -> None:
        if self._fetch_task is not None and not self._fetch_task.done():
            return
        self._fetch_task = self.hass.async_create_background_task(
            self._async_fetch_api_image(), name="deepal_vehicle_image"
        )

    async def _async_fetch_api_image(self) -> bytes | None:
        while url := self._source_url:
            data = await self._async_download(url)
            if self._source_url == url:
                return data
        return None

    async def _async_download(self, url: str) -> bytes | None:
        try:
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=API_IMAGE_FETCH_TIMEOUT)
            ) as response:
                response.raise_for_status()
                data = await response.read()
            content_type = _sniff_content_type(data)
            if content_type is None:
                raise ValueError(f"not a recognised image ({len(data)} bytes)")
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            self._failed_at = time.monotonic()
            log = _LOGGER.debug if self._warned else _LOGGER.warning
            self._warned = True
            log("Deepal: vehicle image fetch failed (%s: %s); using the bundled picture", type(err).__name__, err)
            return None
        self._image_bytes = data
        self._image_bytes_url = url
        self._failed_at = None
        self._warned = False
        self._attr_content_type = content_type
        self._attr_image_last_updated = datetime.now(UTC)
        if self.hass is not None and self.entity_id:
            self.async_write_ha_state()
        return data

    async def async_image(self) -> bytes | None:
        if not self._source_url:
            return self._image_bytes if self._image_bytes is not None else await self._async_fallback()
        if self._image_bytes is not None and self._image_bytes_url == self._source_url:
            return self._image_bytes
        if self._failed_at is not None and time.monotonic() - self._failed_at < API_IMAGE_RETRY_AFTER:
            return self._image_bytes if self._image_bytes is not None else await self._async_fallback()
        self._async_start_fetch()
        task = self._fetch_task
        if task is None:
            return self._image_bytes if self._image_bytes is not None else await self._async_fallback()
        try:
            data = await asyncio.wait_for(asyncio.shield(task), timeout=API_IMAGE_WAIT)
        except TimeoutError:
            data = None
        if data is not None:
            return data
        return self._image_bytes if self._image_bytes is not None else await self._async_fallback()
