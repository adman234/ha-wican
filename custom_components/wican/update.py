"""Update platform for WiCAN integration."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
import logging
import re
import secrets
from typing import TYPE_CHECKING, Any, cast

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
    OTA_FORM_FIELD,
    OTA_LEGACY_ENDPOINT,
    OTA_V6_ENDPOINT,
)
from .device_tls import device_request
from .entity import MeatPiEntity
from .exceptions import (
    FirmwareDownloadError,
    FirmwareUploadError,
    FirmwareVersionNotFoundError,
)
from .helpers import (
    device_auth_headers,
    note_device_auth_required,
    note_device_certificate_changed,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import MeatPiConfigEntry

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1  # Only one update at a time


def _looks_like_release(version: str) -> bool:
    """Return True when the version resembles a release tag rather than a SHA.

    Preconditioning release tags look like "4.20_eb-0.1.2-beta"; a build from
    a branch reports the abbreviated commit it was built from, e.g. "6bfd385".
    """
    return bool(re.match(r"^\d+\.\d+", version.strip()))


def firmware_kind(name: Any) -> str:
    """Return the board a hardware version or a firmware file name stands for.

    Devices report "WiCAN-OBD", "WiCAN-EB-FD", ...; release files are named
    wican-fw_<board>_<version>.bin. Each board needs exactly its own file, so
    a board without one gets an error rather than another board's firmware.
    """
    text = str(name or "").lower()
    if "pro" in re.split(r"[^a-z0-9]+", text):
        return "pro"
    for board, words in (
        ("eb-fd", ("eb-fd",)),
        ("proto", ("proto", "custom")),  # renamed in 4.20_eb-1.0.0-rc.1
        ("usb", ("usb",)),
    ):
        if any(word in text for word in words):
            return board
    # Every other device is an original WiCAN; a file has to say so.
    return "obd" if "obd" in text or not text.endswith(".bin") else "unknown"


class _DeviceAuthRequiredError(FirmwareUploadError):
    """The device answered an upload with 401: it asks for its admin password.

    Not an aiohttp error on purpose: the fallbacks of the upload (the
    legacy route, the fixed-length body) catch those and try on.
    """


class _DeviceCertificateChangedError(FirmwareUploadError):
    """The device met an upload with another certificate than the kept one.

    Not an aiohttp error, for the same reason: no fallback is tried, and
    the firmware file was not sent to whoever answered.
    """


def _tag_version(release: dict[str, Any] | None) -> str:
    """Version part of a release's tag, null-safe and prefix-insensitive.

    GitHub can hand back ``"tag_name": null``, and a maintainer may tag
    ``V4.45`` — neither must break the update entity's properties.
    """
    if not release:
        return ""
    return str(release.get("tag_name") or "").lstrip("vV")


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: MeatPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up WiCAN update entity."""
    async_add_entities([MeatPiUpdateEntity(entry)])


class MeatPiUpdateEntity(MeatPiEntity, UpdateEntity):
    """Representation of WiCAN firmware update entity."""

    __slots__ = ("_github_coordinator", "_update_in_progress")

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.SPECIFIC_VERSION
        | UpdateEntityFeature.PROGRESS
    )

    def __init__(self, config_entry: MeatPiConfigEntry) -> None:
        """Initialize the update entity."""
        # Create entity description for parent class
        entity_description = UpdateEntityDescription(
            key="firmware",
            translation_key="firmware",
            device_class=UpdateDeviceClass.FIRMWARE,
        )
        super().__init__(config_entry, entity_description)
        # The update dialog's software name: use the product, not the brand
        # of one product line (an ESPNetlink is not "WiCAN Firmware").
        self._attr_title = (
            f"{config_entry.runtime_data.device_profile.model} Firmware"
        )
        self._github_coordinator = config_entry.runtime_data.github_coordinator
        self._update_in_progress = False

    async def async_added_to_hass(self) -> None:
        """Listen to the releases coordinator as well as the device's.

        A coordinator schedules its periodic refresh only while it has
        listeners. Without this one the releases are never fetched again
        after setup, and a fetch that failed at setup leaves the latest
        version unknown until Home Assistant restarts.
        """
        await super().async_added_to_hass()
        self.async_on_remove(
            self._github_coordinator.async_add_listener(
                self._handle_coordinator_update,
            ),
        )

    def _async_handle_event(self, webhook_id: str, data: dict[str, str]) -> None:
        """Handle WiCAN webhook event.

        Update entity doesn't need webhook events - version info comes from coordinator.
        This is required by MeatPiEntity base class.
        """
        # No action needed - version info updated via coordinator

    @property
    def installed_version(self) -> str | None:
        """Return the installed firmware version.

        Fork: git_version carries the full build string ("v4.20_eb-0.1.2-beta").
        fw_version is built with sscanf("v%ld.%ld") and collapses every
        preconditioning build to "4.20", so it cannot identify a release.
        """
        data = self.coordinator.data or {}
        status = data.get("status", {})
        version = status.get("git_version") if isinstance(status, dict) else None
        if not isinstance(version, str) or not version:
            version = self.config_entry.data.get("git_version")
        if not isinstance(version, str) or not version:
            return None
        return version.lstrip("vV")

    @property
    def latest_version(self) -> str | None:
        """Return the latest firmware version from GitHub."""
        if not self._github_coordinator.data:
            return None
        # A build made from a branch reports a bare commit SHA rather than a
        # release tag, and would never compare equal to any release. Offering
        # an update there is worse than useless: installing it flashes a
        # release over locally built firmware and silently removes whatever
        # that build added. Report no update available instead.
        installed = self.installed_version
        if installed and not _looks_like_release(installed):
            _LOGGER.debug(
                "Installed firmware %s is not a release build; not offering updates",
                installed,
            )
            return installed
        # Compared verbatim against git_version; _normalize_version() strips
        # trailing "p"/"u" markers that only exist in stock meatPi tags.
        return _tag_version(self._github_coordinator.data) or None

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
        # The device-reported version flows in unvalidated from the webhook
        # payload; tolerate a firmware that serializes it as a number and
        # treat anything else as unknown.
        if isinstance(version, (int, float)) and not isinstance(version, bool):
            version = str(version)
        if version is not None and not isinstance(version, str):
            return None
        if not version:
            return version
        # Remove common suffixes: 'p' (PRO), 'u' (USB) — either case, so a
        # maintainer tagging v4.45P cannot leave an eternal update offered.
        return version.rstrip("puPU")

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
        body = str(self._github_coordinator.data.get("body", ""))
        # Truncate to first 500 chars
        return body[:500] + "..." if len(body) > 500 else body

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any,  # noqa: ARG002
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

            # Resolve version (use latest if not specified). Users naturally
            # type the tag forms ("v4.45", "4.45p"); normalize them the same
            # way release tags are normalized so the lookup can match.
            if isinstance(version, str):
                version = version.strip().lstrip("vV")
            target_version = version or self.latest_version
            if not target_version:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="no_firmware_version",
                )

            _LOGGER.info("Starting firmware update to version %s", target_version)

            # Step 1: Download firmware from GitHub (50% of progress)
            self._attr_update_percentage = 50
            self.async_write_ha_state()
            firmware_data, firmware_filename = await self._download_firmware(target_version)

            # Step 2: Upload firmware to device (50% to 100%)
            self._attr_update_percentage = 75
            self.async_write_ha_state()
            await self._upload_firmware_to_device(firmware_data, firmware_filename)

            _LOGGER.info("Firmware update initiated successfully")

            # Update complete - device will reboot
            self._attr_update_percentage = 100
            self.async_write_ha_state()

            # Wait for device to start updating, then refresh
            await asyncio.sleep(FIRMWARE_UPDATE_REBOOT_DELAY)
            await self.coordinator.async_request_refresh()

        except FirmwareVersionNotFoundError as err:
            _LOGGER.exception("Firmware update failed")
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="version_not_found",
                translation_placeholders={"version": str(target_version or "")},
            ) from err
        except FirmwareDownloadError as err:
            _LOGGER.exception("Firmware update failed")
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_download_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except _DeviceCertificateChangedError as err:
            # No traceback: nothing broke, the user is asked.
            _LOGGER.warning(
                "Firmware update of %s not started: the device does not show "
                "the certificate kept for it",
                self.config_entry.title,
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="device_certificate_changed",
            ) from err
        except _DeviceAuthRequiredError as err:
            # No traceback: the device is fine, it asks for its password.
            _LOGGER.warning(
                "Firmware update of %s not started: the device asks for its "
                "admin password",
                self.config_entry.title,
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="device_auth_required",
            ) from err
        except FirmwareUploadError as err:
            _LOGGER.exception("Firmware update failed")
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_upload_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        finally:
            self._update_in_progress = False
            self._attr_in_progress = False
            self._attr_update_percentage = None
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

            # Fork: preconditioning builds all ship as prereleases, and both
            # hardware variants are assets on the same release, so match on
            # the tag alone.
            if not isinstance(releases, list):
                releases = []
            for release in releases:
                if not isinstance(release, dict) or _tag_version(release) != version:
                    continue
                _LOGGER.info("Found GitHub release %s", _tag_version(release))
                return cast("dict[str, Any]", release)

            raise FirmwareVersionNotFoundError(
                f"Version {version} not found in GitHub releases for this device type",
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
        normalized_latest = _tag_version(self._github_coordinator.data)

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

        data = self.coordinator.data or {}
        status = data.get("status", {})
        hw_version = (
            (status.get("hw_version") if isinstance(status, dict) else None)
            or self.config_entry.data.get("hw_version")
            or ""
        )
        device_type = firmware_kind(hw_version)
        firmware_asset = next(
            (
                asset
                for asset in assets
                if str(asset.get("name", "")).lower().endswith(".bin")
                and firmware_kind(asset.get("name")) == device_type
            ),
            None,
        )

        if not firmware_asset:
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

    async def _async_post_to_device(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        data: Any,
        headers: dict[str, str],
    ) -> aiohttp.ClientResponse:
        """One upload request to the device, with the entry's app token.

        The token goes on this request to the device only, never on the
        session. An error status raises as ``raise_for_status()`` does,
        but for a 401: the device asks for its admin password, so the user
        is asked for it (the reauthentication flow) and the upload ends
        here. Until 2026-11-29 the 401 of the V6 route was taken for "no
        such route": the legacy route was tried, was refused the same way,
        and the update failed with a general message (issue #1106).

        An entry with a kept certificate uploads over https, to that
        certificate only (device_tls.device_request). A device that shows
        another one gets nothing: the user is asked, and the upload ends
        here.
        """
        address, tls = device_request(self.config_entry, url)
        try:
            response = await session.post(
                address,
                data=data,
                headers={**headers, **device_auth_headers(self.config_entry)},
                **tls,
            )
        except aiohttp.ServerFingerprintMismatch as err:
            note_device_certificate_changed(
                self.hass, self.config_entry, err.got.hex(),
            )
            raise _DeviceCertificateChangedError(
                "The device shows another certificate than the one kept for it",
            ) from err
        if response.status == HTTPStatus.UNAUTHORIZED:
            await response.read()  # the connection goes back to the pool
            note_device_auth_required(self.hass, self.config_entry)
            raise _DeviceAuthRequiredError("The device asks for its admin password")
        response.raise_for_status()
        return response

    async def _upload_firmware_to_device(self, firmware_data: bytes, firmware_filename: str) -> None:
        """Upload firmware to the device, trying each address it may be at.

        Fork: the stored host is a literal IP captured at discovery, so it goes
        stale whenever DHCP moves the device. Try the address the device most
        recently contacted us from first, then the stored host, and finally the
        mDNS name, which does not change with the lease.
        """
        hosts = self._ota_host_candidates()
        if not hosts:
            raise FirmwareUploadError(
                translation_domain=DOMAIN,
                translation_key="device_unreachable",
            )

        last_error: FirmwareUploadError | None = None
        for device_host in hosts:
            try:
                await self._upload_firmware_to_host(
                    device_host, firmware_data, firmware_filename,
                )
            except (_DeviceAuthRequiredError, _DeviceCertificateChangedError):
                # The device asked for its password, or showed another
                # certificate: the user has to act, and the next address is
                # the same device, so the upload ends here (as upstream's does).
                raise
            except FirmwareUploadError as err:
                last_error = err
                _LOGGER.warning("Firmware upload to %s failed: %s", device_host, err)
                continue
            return

        if last_error is None:  # pragma: no cover - hosts is non-empty
            raise FirmwareUploadError(
                translation_domain=DOMAIN,
                translation_key="device_unreachable",
            )
        raise last_error

    def _ota_host_candidates(self) -> list[str]:
        """Return the ordered device base URLs to try for an OTA upload."""
        runtime = self.config_entry.runtime_data
        data = self.config_entry.data

        candidates = (
            runtime.device_ip,
            runtime.cached_resolved_ip,
            runtime.device_host,
            data.get("host"),
            data.get("mdns"),
        )

        hosts: list[str] = []
        for candidate in candidates:
            if not candidate:
                continue
            base = str(candidate).strip()
            if not base.startswith(("http://", "https://")):
                base = f"http://{base}"
            base = base.rstrip("/")
            if base not in hosts:
                hosts.append(base)
        return hosts

    async def _upload_firmware_to_host(
        self, device_host: str, firmware_data: bytes, firmware_filename: str,
    ) -> None:
        """Upload firmware to one device address (upstream's V6-then-legacy routes).

        Args:
            device_host: Base URL of the device (http://...)
            firmware_data: Binary firmware data
            firmware_filename: Original filename from GitHub release (e.g., wican-fw_obd_pro_v445p.bin)

        """
        # Get the session without timeout/connector limits that might interfere
        session = async_get_clientsession(self.hass, verify_ssl=False)

        # Contract v2 route first: raw octet-stream to /api/ota/upload.
        v6_url = f"{device_host.rstrip('/')}{OTA_V6_ENDPOINT}"
        _LOGGER.debug(
            "Uploading firmware %s (%d bytes) to %s",
            firmware_filename, len(firmware_data), v6_url,
        )
        try:
            async with asyncio.timeout(FIRMWARE_UPLOAD_TIMEOUT):
                response = await self._async_post_to_device(
                    session,
                    v6_url,
                    data=firmware_data,
                    headers={"Content-Type": "application/octet-stream"},
                )
                await response.read()
        except aiohttp.ClientConnectorError as err:
            # Fork: nothing answered at this address. The legacy route would
            # fail the same way; let the caller try the next address.
            raise FirmwareUploadError(
                f"Device not reachable at {device_host}: {err}",
            ) from err
        except (TimeoutError, aiohttp.ClientError) as err:
            # Migration bridge: pre-v5 firmware only serves the legacy
            # upload route — the very path users take to REACH v5/v6.
            _LOGGER.info(
                "V6 OTA route unavailable (%s); using the legacy upload "
                "route (pre-v5 firmware migration bridge)",
                err,
            )
        else:
            _LOGGER.info("Firmware uploaded successfully to device (V6 route)")
            return

        url = f"{device_host.rstrip('/')}{OTA_LEGACY_ENDPOINT}"
        _LOGGER.debug("Uploading firmware %s (%d bytes) to %s", firmware_filename, len(firmware_data), url)

        # Fork: build the multipart body by hand instead of with aiohttp.FormData.
        # The legacy handler (main/config_server.c) is not a multipart parser: it
        # looks for the Content-Type line and takes what follows the next blank
        # line as the image. FormData sends Content-Type before
        # Content-Disposition, so the device would flash header text, reject it
        # and answer 500. Content-Type must stay the last part header.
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

        try:
            async with asyncio.timeout(FIRMWARE_UPLOAD_TIMEOUT):
                response = await self._async_post_to_device(
                    session,
                    url,
                    data=body,
                    headers={
                        "Accept": "*/*",
                        "Connection": "keep-alive",
                        "Content-Type": f"multipart/form-data; boundary={boundary}",
                        "Content-Length": str(len(body)),
                    },
                )
                await response.text()

            _LOGGER.info("Firmware uploaded successfully to device")

        except TimeoutError as err:
            raise FirmwareUploadError(
                "Timeout uploading firmware to device",
            ) from err
        except aiohttp.ClientError as err:
            raise FirmwareUploadError(
                f"Failed to upload firmware to device: {err}",
            ) from err



    @property
    def available(self) -> bool:
        """Return if entity is available."""
        # Available if we have version info from device
        return self.installed_version is not None
