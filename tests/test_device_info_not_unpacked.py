# ruff: noqa: S101 -- asserts are the contract under test
"""The panel device is registered without unpacking a DeviceInfo."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator, Mapping
import dataclasses
import logging
from pathlib import Path
import traceback
from typing import TYPE_CHECKING, Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.elke27 import entity
from custom_components.elke27.const import CONF_PANEL_MAC, DOMAIN
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import format_mac
from tests.conftest import PANEL_MAC

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from tests.conftest import ClientHarness

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components" / "elke27"
FRAME_LOGGER = "homeassistant.helpers.frame"
RAW_MAC = "00005E005301"
FORMATTED_MAC = "00:00:5e:00:53:01"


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
    assert device.identifiers == {(DOMAIN, format_mac(PANEL_MAC))}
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


@pytest.mark.parametrize(
    ("entry_mac", "snapshot_mac"),
    [(None, RAW_MAC), (RAW_MAC, None)],
    ids=["snapshot", "entry"],
)
async def test_a_raw_panel_mac_registers_in_formatted_form(
    hass: HomeAssistant,
    mock_client: ClientHarness,
    mock_config_entry: MockConfigEntry,
    entry_mac: str | None,
    snapshot_mac: str | None,
) -> None:
    """A raw panel MAC, from the snapshot or the entry, registers formatted."""
    data = {**mock_config_entry.data, CONF_PANEL_MAC: entry_mac}
    snapshot = mock_client.snapshot
    mock_client.snapshot = dataclasses.replace(
        snapshot, panel=dataclasses.replace(snapshot.panel, mac=snapshot_mac)
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=mock_config_entry.title,
        unique_id=mock_config_entry.unique_id,
        data=data,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    device = dr.async_get(hass).async_get(coordinator.panel_device_id)
    assert device is not None
    assert device.identifiers == {(DOMAIN, FORMATTED_MAC)}
    assert device.connections == {("mac", FORMATTED_MAC)}


class _RecordingDeviceInfo(Mapping[str, Any]):
    """A device info that records every keys() call made from the integration."""

    def __init__(self, unpacked: list[str], fields: dict[str, Any]) -> None:
        """Hold the fields like a DeviceInfo would, recording into unpacked."""
        self._unpacked = unpacked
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
        caller = traceback.extract_stack(limit=2)[0]
        path = Path(caller.filename)
        if path.resolve().is_relative_to(PACKAGE):
            self._unpacked.append(f"{path.name}:{caller.lineno}")
        return self._fields.keys()


@dataclasses.dataclass
class _Recorder:
    """The device infos the integration built and the frames that unpacked them."""

    built: list[str] = dataclasses.field(default_factory=list)
    unpacked: list[str] = dataclasses.field(default_factory=list)

    def factory(self, kind: str) -> Callable[..., _RecordingDeviceInfo]:
        """Return a stand-in for the named device info class."""

        def build(**fields: Any) -> _RecordingDeviceInfo:
            self.built.append(kind)
            return _RecordingDeviceInfo(self.unpacked, fields)

        return build


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    """Replace DeviceInfo and ChildDeviceInfo in entity.py with recording doubles."""
    recorder = _Recorder()
    monkeypatch.setattr(entity, "DeviceInfo", recorder.factory("DeviceInfo"))
    monkeypatch.setattr(entity, "ChildDeviceInfo", recorder.factory("ChildDeviceInfo"))
    return recorder


@pytest.mark.usefixtures("mock_client")
async def test_setup_does_not_unpack_a_device_info(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    recorder: _Recorder,
) -> None:
    """No integration frame calls keys() on a device info during setup, on any HA."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert "DeviceInfo" in recorder.built
    assert recorder.unpacked == []


@pytest.mark.usefixtures("mock_client")
async def test_setup_does_not_unpack_a_child_device_info(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    recorder: _Recorder,
) -> None:
    """A 0.2.0 child area device gets a ChildDeviceInfo that is never unpacked."""
    mock_config_entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    key = format_mac(PANEL_MAC)
    panel = registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, key)},
        name="Test Panel",
    )
    registry.async_get_or_create_child(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, f"{key}:area:1")},
        name="House",
        parent_device_id=panel.id,
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert "ChildDeviceInfo" in recorder.built
    assert recorder.unpacked == []
