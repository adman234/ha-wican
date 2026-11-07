"""Update platform for WiCAN integration."""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    DOMAIN,
    FIRMWARE_DOWNLOAD_TIMEOUT,
    FIRMWARE_UPDATE_REBOOT_DELAY,
    FIRMWARE_UPLOAD_TIMEOUT,
    GITHUB_API_RELEASES_URL,
    GITHUB_API_TIMEOUT,
    GITHUB_OWNER,
    GITHUB_REPO,
    OTA_ENDPOINT,
    OTA_FORM_FIELD,
)
from .entity import WiCANEntity
from .exceptions import (
    FirmwareDownloadError,
    FirmwareUploadError,
    FirmwareVersionNotFoundError,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import WiCANConfigEntry

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1  # Only one update at a time


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: WiCANConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up WiCAN update entity."""
    async_add_entities([WiCANUpdateEntity(entry)])


class WiCANUpdateEntity(WiCANEntity, UpdateEntity):
    """Representation of WiCAN firmware update entity."""

    __slots__ = ("_github_coordinator", "_update_in_progress")

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.SPECIFIC_VERSION
        | UpdateEntityFeature.PROGRESS
    )

    def __init__(self, config_entry: WiCANConfigEntry) -> None:
        """Initialize the update entity."""
        # Create entity description for parent class
        entity_description = UpdateEntityDescription(
            key="firmware",
            name="Firmware",
            device_class=UpdateDeviceClass.FIRMWARE,
        )
        super().__init__(config_entry, entity_description)
        self._attr_title = "WiCAN Firmware"
        self._github_coordinator = config_entry.runtime_data.github_coordinator
        self._update_in_progress = False

    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle WiCAN webhook event.

        Update entity doesn't need webhook events - version info comes from coordinator.
        This is required by WiCANEntity base class.
        """
        # No action needed - version info updated via coordinator

    @property
    def installed_version(self) -> str | None:
        """Return the installed firmware version."""
        # git_version carries the full build string ("v4.20_eb-0.1.2-beta").
        # fw_version is built with sscanf("v%ld.%ld") and collapses every
        # preconditioning build to "4.20", so it cannot identify a release.
        status = self.coordinator.data.get("status", {})
        version = status.get("git_version") or self.config_entry.data.get("git_version")
        if not version:
            return None
        return str(version).lstrip("v")

    @property
    def latest_version(self) -> str | None:
        """Return the latest firmware version from GitHub."""
        if not self._github_coordinator.data:
            return None
        # Compared verbatim against git_version; _normalize_version() strips
        # trailing "p"/"u" markers that only exist in stock meatPi tags.
        return self._github_coordinator.data.get("tag_name", "").lstrip("v") or None

    def _normalize_version(self, version: str | None) -> str | None:
        """Normalize version string by removing device-specific suffixes.

        Device firmware versions are reported without suffixes (e.g., "4.46"),
        but GitHub releases include suffixes (e.g., "4.45p" for PRO, "4.13u" for USB).
        Strip these suffixes to enable proper version comparison.

        Examples:
            "4.45p" -> "4.45"  (PRO)
            "4.13u" -> "4.13"  (USB)
            "4.46"  -> "4.46"  (already normalized)
        """
        if not version:
            return version
        # Remove common suffixes: 'p' (PRO), 'u' (USB)
        return version.rstrip("pu")

    @property
    def release_url(self) -> str | None:
        """Return the URL for release notes."""
        if not self._github_coordinator.data:
            return None
        return self._github_coordinator.data.get("html_url")

    @property
    def release_summary(self) -> str | None:
        """Return the release notes summary."""
        if not self._github_coordinator.data:
            return None
        body = self._github_coordinator.data.get("body", "")
        # Truncate to first 500 chars
        return body[:500] + "..." if len(body) > 500 else body

    async def async_install(
        self, version: str | None, _backup: bool, **_kwargs: Any,
    ) -> None:
        """Install firmware update."""
        if self._update_in_progress:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="update_in_progress",
            )

        try:
            self._update_in_progress = True
            self._attr_in_progress = True
            self.async_write_ha_state()

            # Resolve version (use latest if not specified)
            target_version = version or self.latest_version
            if not target_version:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="no_firmware_version",
                )

            _LOGGER.info("Starting firmware update to version %s", target_version)

            # Step 1: Download firmware from GitHub (50% of progress)
            self._attr_in_progress = 50
            self.async_write_ha_state()
            firmware_data, firmware_filename = await self._download_firmware(target_version)

            # Step 2: Upload firmware to device (50% to 100%)
            self._attr_in_progress = 75
            self.async_write_ha_state()
            await self._upload_firmware_to_device(firmware_data, firmware_filename)

            _LOGGER.info("Firmware update initiated successfully")

            # Update complete - device will reboot
            self._attr_in_progress = 100
            self.async_write_ha_state()

            # Wait for device to start updating, then refresh
            await asyncio.sleep(FIRMWARE_UPDATE_REBOOT_DELAY)
            await self.coordinator.async_request_refresh()

        except (
            FirmwareDownloadError,
            FirmwareUploadError,
            FirmwareVersionNotFoundError,
        ) as err:
            _LOGGER.exception("Firmware update failed")
            raise HomeAssistantError(str(err)) from err
        finally:
            self._update_in_progress = False
            self._attr_in_progress = False
            self.async_write_ha_state()

    async def _fetch_github_release(self, version: str) -> dict[str, Any]:
        """Fetch a specific release from GitHub API.

        Args:
            version: Version to fetch (normalized, without 'v' prefix or suffixes)

        Returns:
            Release data dict from GitHub API

        """
        url = GITHUB_API_RELEASES_URL.format(
            owner=GITHUB_OWNER,
            repo=GITHUB_REPO,
        )

        session = async_get_clientsession(self.hass)

        try:
            async with asyncio.timeout(GITHUB_API_TIMEOUT):
                response = await session.get(
                    url,
                    headers={"Accept": "application/vnd.github.v3+json"},
                )
                response.raise_for_status()
                releases = await response.json()

            # Preconditioning builds all ship as prereleases, and both hardware
            # variants are assets on the same release, so match on the tag alone.
            for release in releases:
                tag_name = release.get("tag_name", "").lstrip("v")
                if tag_name != version:
                    continue

                _LOGGER.info(
                    "Found GitHub release %s for version %s", tag_name, version,
                )
                return release

            raise FirmwareVersionNotFoundError(
                f"Version {version} not found in GitHub releases",
            )

        except TimeoutError as err:
            raise FirmwareDownloadError(
                "Timeout fetching GitHub releases",
            ) from err
        except aiohttp.ClientError as err:
            raise FirmwareDownloadError(
                f"Failed to fetch GitHub releases: {err}",
            ) from err

    async def _download_firmware(self, version: str) -> tuple[bytes, str]:  # noqa: C901, PLR0912, PLR0915
        """Download firmware binary from GitHub release assets.

        Args:
            version: Version to download (without 'v' prefix, normalized without suffixes)

        Returns:
            Tuple of (firmware_data, filename)

        """
        # Fetch specific release from GitHub if version differs from latest
        normalized_latest = self._normalize_version(
            self._github_coordinator.data.get("tag_name", "").lstrip("v")
            if self._github_coordinator.data else None,
        )

        # If requesting a different version than the cached latest, fetch it from GitHub
        if version != normalized_latest:
            release_data = await self._fetch_github_release(version)
        else:
            # Use cached coordinator data for latest version
            release_data = self._github_coordinator.data

        if not release_data:
            raise FirmwareDownloadError(
                f"Could not find GitHub release for version {version}",
            )

        # Find firmware asset in release
        assets = release_data.get("assets", [])
        if not assets:
            raise FirmwareVersionNotFoundError(
                f"No assets found in release {version}",
            )

        # Determine device type from hardware version
        status = self.coordinator.data.get("status", {})
        hw_version = (
            status.get("hw_version") or self.config_entry.data.get("hw_version", "")
        ).lower()
        # Preconditioning releases carry two assets:
        # - wican-fw_obd_*.bin     WiCAN original (esp32c3)
        # - wican-fw_custom_*.bin  customised MITM board (esp32s3)
        wants_custom = "custom" in hw_version
        firmware_asset = None
        for asset in assets:
            name = asset.get("name", "").lower()
            if not name.endswith(".bin"):
                continue

            has_custom = "custom" in name
            if has_custom == wants_custom:
                firmware_asset = asset
                break

        if not firmware_asset:
            device_type = "custom" if wants_custom else "OBD"
            raise FirmwareVersionNotFoundError(
                f"No {device_type} firmware found in release {version}",
            )

        download_url = firmware_asset.get("browser_download_url")
        if not download_url:
            raise FirmwareDownloadError(
                "No download URL found for firmware asset",
            )

        firmware_filename = firmware_asset.get("name", "firmware.bin")

        _LOGGER.debug(
            "Downloading firmware from %s (asset: %s)",
            download_url,
            firmware_filename,
        )

        session = async_get_clientsession(self.hass)
        try:
            async with asyncio.timeout(FIRMWARE_DOWNLOAD_TIMEOUT):
                response = await session.get(download_url)
                response.raise_for_status()
                firmware_data = await response.read()
        except aiohttp.ClientResponseError as err:
            if err.status == 404:
                raise FirmwareVersionNotFoundError(
                    f"Firmware asset not found at {download_url}",
                ) from err
            raise FirmwareDownloadError(
                f"Failed to download firmware: HTTP {err.status}",
            ) from err
        except TimeoutError as err:
            raise FirmwareDownloadError(
                "Timeout downloading firmware from GitHub",
            ) from err
        except aiohttp.ClientError as err:
            raise FirmwareDownloadError(
                f"Network error downloading firmware: {err}",
            ) from err
        else:
            _LOGGER.info(
                "Downloaded firmware %s (%d bytes)",
                firmware_filename,
                len(firmware_data),
            )
            return firmware_data, firmware_filename

    async def _upload_firmware_to_device(self, firmware_data: bytes, firmware_filename: str) -> None:
        """Upload firmware to device OTA endpoint.

        Args:
            firmware_data: Binary firmware data
            firmware_filename: Original filename from GitHub release (e.g., wican-fw_obd_pro_v445p.bin)

        """
        urls = self._ota_endpoint_candidates()
        if not urls:
            raise FirmwareUploadError(
                translation_domain=DOMAIN,
                translation_key="device_unreachable",
            )

        # Get the session without timeout/connector limits that might interfere
        session = async_get_clientsession(self.hass, verify_ssl=False)

        last_error: Exception | None = None
        for url in urls:
            _LOGGER.debug(
                "Uploading firmware %s (%d bytes) to %s",
                firmware_filename,
                len(firmware_data),
                url,
            )
            try:
                await self._async_post_firmware(session, url, firmware_data, firmware_filename)
            except (TimeoutError, aiohttp.ClientError) as err:
                last_error = err
                _LOGGER.warning("Firmware upload to %s failed: %s", url, err)
                continue

            _LOGGER.info("Firmware uploaded successfully to device at %s", url)
            return

        if isinstance(last_error, TimeoutError):
            raise FirmwareUploadError(
                "Timeout uploading firmware to device",
            ) from last_error

        raise FirmwareUploadError(
            f"Failed to upload firmware to device: {last_error}",
        ) from last_error

    def _ota_endpoint_candidates(self) -> list[str]:
        """Return the ordered OTA URLs to try for this device.

        The stored host is a literal IP captured at discovery, so it goes stale
        whenever DHCP moves the device. Try the address the device most recently
        contacted us from first, then the stored host, and finally the mDNS name,
        which does not change with the lease.
        """
        runtime = self.config_entry.runtime_data
        data = self.config_entry.data

        candidates = (
            runtime.device_ip,
            runtime.cached_resolved_ip,
            runtime.device_host,
            data.get("host"),
            data.get("mdns"),
        )

        urls: list[str] = []
        for candidate in candidates:
            if not candidate:
                continue
            base = str(candidate).strip()
            if not base.startswith(("http://", "https://")):
                base = f"http://{base}"
            url = f"{base.rstrip('/')}{OTA_ENDPOINT}"
            if url not in urls:
                urls.append(url)
        return urls

    async def _async_post_firmware(
        self,
        session: aiohttp.ClientSession,
        url: str,
        firmware_data: bytes,
        firmware_filename: str,
    ) -> None:
        """Upload the image to one OTA endpoint, raising if it does not take."""
        # Attempt 1: regular multipart upload (may use chunked transfer encoding).
        # Now that device firmware supports multipart+chunked, prefer this simpler path.
        try:
            async with asyncio.timeout(FIRMWARE_UPLOAD_TIMEOUT):
                form_data = aiohttp.FormData()
                form_data.add_field(
                    OTA_FORM_FIELD,
                    firmware_data,
                    filename=firmware_filename,
                    content_type="application/octet-stream",
                )

                response = await session.post(
                    url,
                    data=form_data,
                    headers={
                        "Accept": "*/*",
                        "Connection": "keep-alive",
                    },
                )
                response.raise_for_status()
                await response.text()
        except aiohttp.ClientConnectorError:
            # Nothing answered at this address. The fixed Content-Length retry
            # below only helps a device that is reachable but mishandles chunked
            # bodies, so skip it and let the caller try the next candidate.
            raise
        except (TimeoutError, aiohttp.ClientError) as err:
            # Attempt 2: fallback to fixed Content-Length multipart body.
            # Useful for devices/firmwares that still struggle with chunked uploads.
            _LOGGER.warning(
                "Initial firmware upload attempt failed (%s). Retrying with fixed Content-Length multipart body.",
                err,
            )

            boundary = f"----wican-ha-{secrets.token_hex(16)}"
            header = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{OTA_FORM_FIELD}"; filename="{firmware_filename}"\r\n'
                "Content-Type: application/octet-stream\r\n"
                "\r\n"
            ).encode()
            footer = f"\r\n--{boundary}--\r\n".encode()
            body = header + firmware_data + footer

            _LOGGER.debug(
                "Firmware multipart body size: %d bytes (boundary=%s)",
                len(body),
                boundary,
            )

            async with asyncio.timeout(FIRMWARE_UPLOAD_TIMEOUT):
                response = await session.post(
                    url,
                    data=body,
                    headers={
                        "Accept": "*/*",
                        "Connection": "keep-alive",
                        "Content-Type": f"multipart/form-data; boundary={boundary}",
                        "Content-Length": str(len(body)),
                    },
                )
                response.raise_for_status()
                await response.text()



    @property
    def available(self) -> bool:
        """Return if entity is available."""
        # Available if we have version info from device
        return self.installed_version is not None
