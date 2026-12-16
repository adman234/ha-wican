"""Test the firmware upload to the legacy OTA route.

Separate from test_update.py, which this fork skips as a whole.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientResponseError
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wican.update import MeatPiUpdateEntity


def _legacy_handler_image(body: bytes) -> bytes:
    """Extract the image the way the legacy firmware's upload handler does.

    Mirrors upload_post_handler() in main/config_server.c: find "Type:" after
    the boundary line, skip the rest of that line and one blank line, and drop
    the closing boundary by length.
    """
    boundary_end = body.index(b"\n") + 1
    type_line_end = body.index(b"\n", body.index(b"Type:", boundary_end - 1))
    return body[type_line_end + 3 : len(body) - (boundary_end + 4)]


async def test_legacy_upload_is_readable_by_the_device(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
) -> None:
    """The legacy route gets one upload, whose image the device can find."""
    entity = MeatPiUpdateEntity(init_integration)
    entity.hass = hass

    firmware = b"\xe9\x06\x02/" + bytes(range(256)) * 40
    legacy_posts: list[dict] = []
    ok = AsyncMock()
    ok.raise_for_status = MagicMock()
    missing = AsyncMock()
    missing.raise_for_status = MagicMock(
        side_effect=ClientResponseError(
            request_info=MagicMock(), history=(), status=404,
        ),
    )

    def _route(url: str, **kwargs: object) -> AsyncMock:
        if "/api/ota/" in str(url):
            return missing
        legacy_posts.append(kwargs)
        return ok

    session = MagicMock()
    session.post = AsyncMock(side_effect=_route)
    with patch(
        "custom_components.wican.update.async_get_clientsession",
        return_value=session,
    ):
        await entity._upload_firmware_to_device(firmware, "wican-fw_obd_v420.bin")

    assert len(legacy_posts) == 1
    body = legacy_posts[0]["data"]
    assert isinstance(body, bytes)
    assert legacy_posts[0]["headers"]["Content-Length"] == str(len(body))
    assert _legacy_handler_image(body) == firmware
