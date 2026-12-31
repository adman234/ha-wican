"""Each board gets the release file made for it, and never another board's."""
import pytest

from custom_components.wican.update import firmware_kind

RELEASES = {
    "since rc.1": ["wican-fw_eb-fd_v420_eb-100-rc2.bin", "wican-fw_obd_v420_eb-100-rc2.bin"],
    "before": ["wican-fw_custom_v420_eb-013-beta.bin", "wican-fw_obd_v420_eb-013-beta.bin"],
}


def pick(hardware: str, release: str) -> str | None:
    kind = firmware_kind(hardware)
    return next((n for n in RELEASES[release] if firmware_kind(n) == kind), None)


@pytest.mark.parametrize(
    ("hardware", "release", "expected"),
    [
        ("WiCAN-OBD", "since rc.1", "wican-fw_obd_v420_eb-100-rc2.bin"),
        ("WiCAN-EB-FD", "since rc.1", "wican-fw_eb-fd_v420_eb-100-rc2.bin"),
        ("WiCAN-CUSTOM", "since rc.1", None),
        ("WiCAN-PROTO", "since rc.1", None),
        ("WiCAN-OBD", "before", "wican-fw_obd_v420_eb-013-beta.bin"),
        ("WiCAN-CUSTOM", "before", "wican-fw_custom_v420_eb-013-beta.bin"),
        ("WiCAN-EB-FD", "before", None),
        ("", "since rc.1", "wican-fw_obd_v420_eb-100-rc2.bin"),
    ],
)
def test_board_gets_its_own_file(hardware, release, expected):
    assert pick(hardware, release) == expected


def test_a_file_that_names_no_board_is_never_picked():
    assert firmware_kind("firmware.bin") == "unknown"
