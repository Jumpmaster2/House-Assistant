"""Device information compatibility and optional relationships."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.house_assistant.core.entities import device_info_as_dict
from custom_components.house_assistant.heating.entity import AreaEntity
from custom_components.house_assistant.shutter.entity import WindowEntity


@pytest.mark.parametrize("global_id", [None, "main-device"])
def test_child_device_info(global_id):
    coordinator = MagicMock()
    coordinator.global_device_id = global_id
    coordinator.areas = {"room": SimpleNamespace(name="Room", has_circuit=True, cfg={})}
    coordinator.windows = {"window": SimpleNamespace(name="Window")}
    with patch(
        "custom_components.house_assistant.heating.entity.room_area_name",
        return_value="Living room",
    ):
        room = device_info_as_dict(AreaEntity(coordinator, "room", "test").device_info)
    window = device_info_as_dict(WindowEntity(coordinator, "window", "test").device_info)
    assert room["suggested_area"] == "Living room"
    for info in (room, window):
        if global_id:
            assert info["via_device_id"] == global_id
        else:
            assert "via_device_id" not in info


def test_device_info_as_dict_supports_dataclass_form():
    info = MagicMock()
    info.as_dict.return_value = {"name": "test"}
    assert device_info_as_dict(info) == {"name": "test"}
