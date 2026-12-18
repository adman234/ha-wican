"""Fork: the firmware upload tries several addresses of the device.

Upstream's upload tests in test_device_auth.py and test_device_tls.py expect
one request to the stored host. This fork tries the address the device last
pushed from first, then the stored host, then the mDNS name (update.py,
_ota_host_candidates), so those tests are skipped in conftest.py and their
promises are checked here with the address list fixed:

- the app token and the kept certificate go with the upload at whichever
  address answers;
- a device that asks for its admin password (401), or that shows another
  certificate, ends the upload: no other address and no legacy route is
  tried, and the user is asked.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import aiohttp
from homeassistant.exceptions import HomeAssistantError
import pytest
from yarl import URL

from custom_components.wican.update import MeatPiUpdateEntity

from .test_device_tls import (
    PASSWORD,
    TOKEN,
    _api,
    _bearer,
    _device,
    _entry,
    _reauth_flows,
    _secrets_in_clear,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

# As in test_device_tls.py: the real registration, and in the flows the real
# questions to the simulated device (which certificate it shows).
pytestmark = [
    pytest.mark.real_webhook_registration,
    pytest.mark.real_auth_preflight,
]

GONE = "http://wican-gone.local"  # an address where nothing answers any more
OTHER = "http://wican-other.local"  # an address that must not be tried


@pytest.fixture
def mock_capability_probe() -> None:
    """Override conftest's autouse stub, as test_device_tls.py does."""
    return


def _hosts_called(aioclient_mock: Any) -> set[str]:
    return {URL(str(call[1])).host for call in aioclient_mock.mock_calls}


def _entity(sim: Any, hass: HomeAssistant) -> MeatPiUpdateEntity:
    entity = MeatPiUpdateEntity(_entry(sim))
    entity.hass = hass
    entity.entity_id = "update.wican_pro_sim_firmware"
    return entity


async def test_upload_after_a_dead_address_carries_token_and_certificate(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The next address gets the same request: https to the kept certificate, with the token."""
    sim = await _device(
        hass, hass_client, aioclient_mock,
        password=PASSWORD, holds_token=True, kept=True,
    )
    api = _api(sim)
    host = _entry(sim).data["host"]
    aioclient_mock.post(
        f"{GONE}/api/ota/upload",
        exc=aiohttp.ClientConnectorError(MagicMock(), OSError(111, "refused")),
    )
    aioclient_mock.post(
        GONE.replace("http://", "https://") + "/api/ota/upload",
        exc=aiohttp.ClientConnectorError(MagicMock(), OSError(111, "refused")),
    )
    entity = _entity(sim, hass)

    with patch.object(MeatPiUpdateEntity, "_ota_host_candidates", return_value=[GONE, host]):
        await entity._upload_firmware_to_device(  # noqa: SLF001
            b"firmware", "wican-fw_obd_pro_v600p.bin",
        )

    assert api.tls_seen[-1] == ("POST", "/api/ota/upload", "https")
    assert api.authorization_of("POST", "/api/ota/upload") == [_bearer(TOKEN)]
    assert api.count("POST", "/upload/ota.bin") == 0
    assert _secrets_in_clear(api) == set()


async def test_password_request_ends_the_upload_at_the_first_address(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """A 401 is the device itself: the next address is not tried, the user is asked."""
    sim = await _device(hass, hass_client, aioclient_mock, password=PASSWORD, holds_token=True)
    api = _api(sim)
    api.change_password("another-password")
    host = _entry(sim).data["host"]
    entity = _entity(sim, hass)

    with (
        patch.object(MeatPiUpdateEntity, "_ota_host_candidates", return_value=[host, OTHER]),
        patch.object(entity, "_download_firmware", return_value=(b"firmware", "fw.bin")),
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(HomeAssistantError) as refused,
    ):
        await entity.async_install("6.0.0", backup=False)
    await hass.async_block_till_done()

    assert refused.value.translation_key == "device_auth_required"
    assert api.count("POST", "/api/ota/upload") == 1
    assert api.count("POST", "/upload/ota.bin") == 0
    assert URL(OTHER).host not in _hosts_called(aioclient_mock)
    assert len(_reauth_flows(hass, sim)) == 1


async def test_another_certificate_ends_the_upload_at_the_first_address(
    hass: HomeAssistant, hass_client: Any, aioclient_mock: Any,
) -> None:
    """The firmware goes to no other address, and the user is asked about the certificate."""
    sim = await _device(hass, hass_client, aioclient_mock, kept=True)
    api = _api(sim)
    api.factory_reset()
    host = _entry(sim).data["host"]
    entity = _entity(sim, hass)

    with (
        patch.object(MeatPiUpdateEntity, "_ota_host_candidates", return_value=[host, OTHER]),
        patch.object(entity, "_download_firmware", return_value=(b"firmware", "fw.bin")),
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(HomeAssistantError) as refused,
    ):
        await entity.async_install("6.0.0", backup=False)
    await hass.async_block_till_done()

    assert refused.value.translation_key == "device_certificate_changed"
    assert api.count("POST", "/api/ota/upload") == 0
    assert api.count("POST", "/upload/ota.bin") == 0
    assert URL(OTHER).host not in _hosts_called(aioclient_mock)
    assert [flow["step_id"] for flow in _reauth_flows(hass, sim)] == ["certificate"]
