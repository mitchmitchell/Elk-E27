# ruff: noqa: S101 -- asserts are the contract under test
"""The panel device is registered without unpacking a DeviceInfo."""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
import logging
from pathlib import Path
import traceback
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from custom_components.elke27 import entity
from custom_components.elke27.const import DOMAIN
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import format_mac
from tests.conftest import PANEL_MAC

if TYPE_CHECKING:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from homeassistant.core import HomeAssistant

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components" / "elke27"
FRAME_LOGGER = "homeassistant.helpers.frame"


def _is_device_info_expression(node: ast.expr) -> bool:
    text = ast.unparse(node).lower()
    return "device_info" in text or "deviceinfo" in text


def _unpacked_device_infos(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        values: list[ast.expr] = []
        if isinstance(node, ast.Call):
            values = [kw.value for kw in node.keywords if kw.arg is None]
        elif isinstance(node, ast.Dict):
            values = [
                value
                for key, value in zip(node.keys, node.values, strict=True)
                if key is None
            ]
        found.extend(
            f"{path.name}:{node.lineno} unpacks {ast.unparse(value)}"
            for value in values
            if _is_device_info_expression(value)
        )
    return found


def test_no_device_info_is_unpacked_with_double_star() -> None:
    """Home Assistant 2026.12 deprecates unpacking a DeviceInfo; none may remain."""
    found: list[str] = []
    for path in sorted(PACKAGE.rglob("*.py")):
        found.extend(_unpacked_device_infos(path))
    assert not found, "\n".join(found)


def test_the_scan_finds_a_device_info_unpack(tmp_path: Path) -> None:
    """The scan reports both call and dict-display unpacking of a device info."""
    source = tmp_path / "sample.py"
    source.write_text(
        "register(id, **device_info_for_entry(c, e))\n"
        "merged = {**info, **DeviceInfo()}\n",
        encoding="utf-8",
    )
    assert _unpacked_device_infos(source) == [
        "sample.py:1 unpacks device_info_for_entry(c, e)",
        "sample.py:2 unpacks DeviceInfo()",
    ]


@pytest.mark.usefixtures("mock_client")
async def test_setup_registers_the_panel_device_fields(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The panel device keeps its identifiers, MAC connection and name."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = mock_config_entry.runtime_data.coordinator
    device = dr.async_get(hass).async_get(coordinator.panel_device_id)
    assert device is not None
    assert device.name == "Test Panel"
    assert any(identifier[0] == DOMAIN for identifier in device.identifiers)
    assert device.connections == {("mac", format_mac(PANEL_MAC))}


@pytest.mark.usefixtures("mock_client")
async def test_setup_raises_no_device_info_frame_warning(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Setup logs no Home Assistant frame warning about a DeviceInfo."""
    caplog.set_level(logging.WARNING, logger=FRAME_LOGGER)
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    offenders = [
        record.getMessage()
        for record in caplog.records
        if record.name == FRAME_LOGGER and "DeviceInfo" in record.getMessage()
    ]
    assert offenders == []


class _RecordingDeviceInfo(Mapping[str, Any]):
    """A device info that records every keys() call made from the integration."""

    calls: ClassVar[list[str]] = []

    def __init__(self, **fields: Any) -> None:
        """Hold the fields like a DeviceInfo would."""
        self._fields = fields

    def __getitem__(self, key: str) -> Any:
        """Return one field."""
        return self._fields[key]

    def __iter__(self) -> Iterator[str]:
        """Iterate the field names."""
        return iter(self._fields)

    def __len__(self) -> int:
        """Count the fields."""
        return len(self._fields)

    def keys(self) -> Any:
        """Record the integration frame that unpacks this device info."""
        frames = [
            f"{Path(frame.filename).name}:{frame.lineno}"
            for frame in traceback.extract_stack()[:-1]
            if Path(frame.filename).resolve().is_relative_to(PACKAGE)
        ]
        if frames:
            _RecordingDeviceInfo.calls.append(frames[-1])
        return self._fields.keys()


@pytest.mark.usefixtures("mock_client")
async def test_setup_does_not_unpack_a_device_info(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No integration frame calls keys() on a device info during setup, on any HA."""
    _RecordingDeviceInfo.calls = []
    monkeypatch.setattr(entity, "DeviceInfo", _RecordingDeviceInfo)
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert _RecordingDeviceInfo.calls == []
