# ruff: noqa: S101 -- asserts are the contract under test
"""The panel device is registered without unpacking a DeviceInfo."""

from __future__ import annotations

import ast
import dataclasses
import logging
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.elke27.const import CONF_PANEL_MAC, DOMAIN
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, format_mac
from tests.conftest import PANEL_MAC, register_0_2_0_child_area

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
async def test_panel_device_name_is_the_reported_panel_name(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The panel device takes the name the panel reports, not the entry title."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Garage Entry",
        unique_id=mock_config_entry.unique_id,
        data=mock_config_entry.data,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    device = dr.async_get(hass).async_get(coordinator.panel_device_id)
    assert device is not None
    assert entry.title == "Garage Entry"
    assert device.name == "Test Panel"


@pytest.mark.parametrize("layout", ["via_device", "child"])
@pytest.mark.usefixtures("mock_client")
async def test_setup_raises_no_device_info_frame_warning(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    layout: str,
) -> None:
    """Setup logs no frame warning about a DeviceInfo or a ChildDeviceInfo."""
    caplog.set_level(logging.WARNING, logger=FRAME_LOGGER)
    mock_config_entry.add_to_hass(hass)
    if layout == "child":
        register_0_2_0_child_area(hass, mock_config_entry)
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


def _panel_devices(hass: HomeAssistant, entry: MockConfigEntry) -> list[dr.DeviceEntry]:
    return [
        device
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        if (DOMAIN, format_mac(PANEL_MAC)) in device.identifiers
    ]


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ((None, None, None), ("E27", "2.6.1", "S1")),
        (("E27-2", "2.7.0", "S2"), ("E27-2", "2.7.0", "S2")),
    ],
    ids=["panel_reports_nothing", "panel_reports_new_values"],
)
async def test_upgrade_keeps_the_panel_device_registered_on_2026_10(
    hass: HomeAssistant,
    mock_client: ClientHarness,
    mock_config_entry: MockConfigEntry,
    reported: tuple[str | None, str | None, str | None],
    expected: tuple[str, str, str],
) -> None:
    """A panel device registered before 2026.12 keeps its id; unreported fields stay."""
    mock_config_entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    key = format_mac(PANEL_MAC)
    before = registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        connections={(CONNECTION_NETWORK_MAC, key)},
        identifiers={(DOMAIN, key)},
        name="Test Panel",
        model="E27",
        sw_version="2.6.1",
        serial_number="S1",
    )
    model, firmware, serial = reported
    snapshot = mock_client.snapshot
    mock_client.snapshot = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(
            snapshot.panel, model=model, firmware=firmware, serial=serial
        ),
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert [device.id for device in _panel_devices(hass, mock_config_entry)] == [
        before.id
    ]
    device = registry.async_get(before.id)
    assert device is not None
    assert (device.model, device.sw_version, device.serial_number) == expected
    assert device.identifiers == {(DOMAIN, key)}
    assert device.connections == {(CONNECTION_NETWORK_MAC, key)}
    assert device.name == "Test Panel"
