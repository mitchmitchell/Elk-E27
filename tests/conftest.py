# ruff: noqa: S101, FBT001 -- asserts are the contract under test; command_result takes its flag positionally
"""Shared fixtures for the Elke27 tests (pytest-homeassistant)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator, Iterator
from contextlib import ExitStack, contextmanager
import dataclasses
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

from elke27_lib import (
    AreaState,
    ArmMode,
    CommandResult,
    Elke27Event,
    EventType,
    LinkKeys,
    PanelInfo,
    PanelSnapshot,
    ZoneState,
    redact_for_diagnostics,
)
from elke27_lib.client import Elke27Client, Result
from elke27_lib.events import ConnectionStateChanged
from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
import pytest
from pytest_homeassistant.common import MockConfigEntry, mock_device_registry
from pytest_homeassistant.syrupy import HomeAssistantSnapshotExtension

from custom_components.elke27.const import (
    CONF_INTEGRATION_ID,
    CONF_LINK_KEYS_JSON,
    CONF_PANEL_MAC,
    DOMAIN,
)
from custom_components.elke27.coordinator import Elke27DataUpdateCoordinator
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers import device_registry as dr

if TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

    from homeassistant.core import HomeAssistant

PANEL_MAC = "00:00:5e:00:53:02"
PANEL_SERIAL = "elk-panel-serial-001"
PANEL_SERIAL_2 = "elk-panel-serial-002"
HOST = "192.0.2.10"
HOST_2 = "192.0.2.20"
PORT = 2101
INTEGRATION_ID = "123456789012"
LINK_KEYS_JSON = LinkKeys(
    tempkey_hex="00", linkkey_hex="11", linkhmac_hex="22"
).to_json()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """
    Give unittest-style tests a current event loop.

    The older tests use unittest (asyncio.run / IsolatedAsyncioTestCase), which
    leaves no current loop behind; the Home Assistant plugin's autouse fixtures
    expect one.
    """
    if item.get_closest_marker("asyncio") is None:
        asyncio.set_event_loop(asyncio.new_event_loop())


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    enable_custom_integrations: None,
) -> None:
    """Load custom_components/elke27 in every Home Assistant test."""
    del enable_custom_integrations


def snapshot_with(snapshot: Any, **maps: Any) -> Any:
    """Return `snapshot` with the given domain maps replaced (read-only views)."""
    return dataclasses.replace(
        snapshot, **{k: MappingProxyType(v) for k, v in maps.items()}
    )


def entity_ids(hass: HomeAssistant, domain: str) -> list[str]:
    """Return the entity ids currently in the state machine for `domain`."""
    return [s.entity_id for s in hass.states.async_all(domain)]


def reauth_flows(
    hass: HomeAssistant, entry: ConfigEntry | None = None
) -> list[ConfigFlowResult]:
    """
    Return the Elke27 reauth flows in progress, optionally only for `entry`.

    With no entry, flows for every Elke27 entry count, so a flow started for
    the wrong entry is still seen.
    """
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["handler"] == DOMAIN
        and flow["context"]["source"] == SOURCE_REAUTH
        and (entry is None or flow["context"]["entry_id"] == entry.entry_id)
    ]


def panel_snapshot() -> PanelSnapshot:
    """Return a small snapshot: one area with one closed zone."""
    return dataclasses.replace(
        PanelSnapshot.empty(),
        panel=PanelInfo(mac=PANEL_MAC, panel_name="Test Panel"),
        areas=MappingProxyType(
            {
                1: AreaState(
                    area_id=1, name="House", ready=True, arm_mode=ArmMode.DISARMED
                )
            }
        ),
        zones=MappingProxyType(
            {1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=False)}
        ),
    )


def pytest_configure(config: pytest.Config) -> None:
    """Register markers used by this suite."""
    config.addinivalue_line(
        "markers",
        "real_discover_host: run async_discover_host without the autouse stub",
    )


@pytest.fixture(autouse=True)
def mock_discover_host(request: pytest.FixtureRequest) -> Generator[AsyncMock | None]:
    """Stub unicast discovery (E1a); default is no reply. Never touches the network."""
    if request.node.get_closest_marker("real_discover_host"):
        yield None
        return
    mock = AsyncMock(return_value=None)
    with patch("custom_components.elke27.panel_mac.async_discover_host", mock):
        yield mock


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """Return a linked Elke27 config entry (no PIN or code is stored)."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Test Panel",
        unique_id=PANEL_MAC,
        data={
            CONF_HOST: HOST,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS_JSON,
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
    )


class ClientHarness:
    """A mocked elke27 client plus helpers to drive it."""

    def __init__(self) -> None:
        """Create the autospecced client."""
        self.client: Any = create_autospec(Elke27Client, instance=True)
        self.client.wait_ready.return_value = True
        self.client.is_ready = True
        self.snapshot = panel_snapshot()
        self.client.get_snapshot.side_effect = lambda: self.snapshot
        self.typed_listeners: list[Callable[[Any], None]] = []
        self.client.subscribe.return_value = MagicMock()

        def _subscribe_typed(listener: Callable[[Any], None]) -> Callable[[], None]:
            self.typed_listeners.append(listener)
            return MagicMock()

        self.client.subscribe_typed.side_effect = _subscribe_typed

    def emit(self, event: Any) -> None:
        """Send a typed event to every subscribed listener."""
        for listener in list(self.typed_listeners):
            listener(event)

    def emit_link(self, event: Any) -> None:
        """Send a connection event to the client.subscribe listeners."""
        for call in list(self.client.subscribe.call_args_list):
            call.args[0](event)


@pytest.fixture
def panel_simulator() -> Generator[SimulatedPanel]:
    """
    Yield a SimulatedPanel whose areas and zones mirror panel_snapshot().

    Area 1 "House" and zone 1 "Front Door", so tests moved onto the simulator
    keep their entity ids. Every client the hub creates is a real elke27 client
    connected to this panel. mock_config_entry is unchanged.
    """
    panel = SimulatedPanel(
        areas={1: SimulatedArea(name="House")},
        zones={1: SimulatedZone(name="Front Door")},
    )
    with simulated_panel_client(panel):
        yield panel


@contextmanager
def simulated_panel_client(panel: SimulatedPanel) -> Iterator[None]:
    """Make every client the hub creates a real elke27 client on `panel`."""
    with patch(
        "custom_components.elke27.coordinator.Elke27Client",
        side_effect=panel.make_client,
    ):
        yield


async def settle_panel(hass: HomeAssistant, panel: SimulatedPanel) -> None:
    """Wait for the panel's queued reports to be dispatched and applied in hass."""
    await panel.settled()
    await hass.async_block_till_done()


type UsePanel = Callable[[SimulatedPanel], SimulatedPanel]


@pytest.fixture
def use_panel() -> Iterator[UsePanel]:
    """Return a function that connects the hub to a panel for this test."""
    with ExitStack() as stack:

        def use(panel: SimulatedPanel) -> SimulatedPanel:
            stack.enter_context(simulated_panel_client(panel))
            return panel

        yield use


def register_0_2_0_child_area(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    area_id: int = 1,
    name: str = "House",
) -> tuple[str, str]:
    """Register the panel and one area as 0.2.0 did, the area as a child device."""
    registry = dr.async_get(hass)
    key = dr.format_mac(PANEL_MAC)
    panel = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, key)},
        name="Test Panel",
    )
    child = registry.async_get_or_create_child(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{key}:area:{area_id}")},
        name=name,
        parent_device_id=panel.id,
    )
    return panel.id, child.id


def store_panel_mac(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Store the discovery MAC, since SimulatedPanel reports no MAC."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PANEL_MAC: PANEL_MAC.replace(":", "")}
    )


@pytest.fixture
def mock_client() -> Generator[ClientHarness]:
    """Patch the elke27 client the hub creates."""
    harness = ClientHarness()
    with patch(
        "custom_components.elke27.coordinator.Elke27Client", return_value=harness.client
    ):
        yield harness


def make_coordinator(
    hass: Any,
    *,
    panel_name: str | None = None,
    link_keys_json: str = "{}",
    host: str = HOST,
    port: int = PORT,
) -> Any:
    """
    Build a coordinator for unit tests without a real config entry.

    Replaces the pre-D3 ``Elke27Hub(hass, host, port, keys, serial, name)``.
    Background tasks go to ``hass.async_create_background_task``, as the hub
    did without an entry, so tests can capture them there.
    """
    entry = MagicMock()
    entry.entry_id = "test-entry"
    entry.title = "Test panel"
    entry.data = {
        CONF_HOST: host,
        CONF_PORT: port,
        CONF_LINK_KEYS_JSON: link_keys_json,
        CONF_INTEGRATION_ID: INTEGRATION_ID,
        "panel": {"panel_name": panel_name} if panel_name else None,
    }
    entry.async_create_background_task.side_effect = lambda hass_, coro, name: (
        hass_.async_create_background_task(coro, name)
    )
    if (
        isinstance(hass, MagicMock)
        and hass.async_create_background_task.side_effect is None
    ):
        hass.async_create_background_task.side_effect = lambda coro, _name: (
            asyncio.get_running_loop().create_task(coro)
        )
    coordinator = Elke27DataUpdateCoordinator(hass, entry)
    # async_setup_entry sets this before the platforms load.
    coordinator.panel_device_id = "panel-device-id"
    return coordinator


def link_event(*, connected: bool) -> Elke27Event:
    """Return the client.subscribe connection event (DISCONNECTED or READY)."""
    return Elke27Event(
        event_type=EventType.READY if connected else EventType.DISCONNECTED,
        data={},
        seq=1,
        timestamp=datetime.now(UTC),
    )


def connection_event(
    *, connected: bool, err_msg: str | None = None
) -> ConnectionStateChanged:
    """Return a library connection event (connected or disconnected)."""
    return ConnectionStateChanged(
        kind="connection",
        at=0.0,
        seq=None,
        classification="BROADCAST",
        route=("system", "connection"),
        session_id=None,
        connected=connected,
        err_msg=err_msg,
    )


def connection_link_event(
    *, connected: bool, err_msg: str | None = None
) -> Elke27Event:
    """Return the CONNECTION event the library hands client.subscribe listeners."""
    typed = connection_event(connected=connected, err_msg=err_msg)
    return Elke27Event(
        event_type=EventType.CONNECTION,
        data=redact_for_diagnostics(dataclasses.asdict(typed)),
        seq=1,
        timestamp=datetime.now(UTC),
    )


class FakeClient:
    """
    Panel behaviour installed on the autospecced client of a loaded entry.

    Writes return a chosen CommandResult; status reads (async_execute) and the
    Q5 CSM refresh (async_refresh_csm) can be held on a gate so a test can
    observe what runs concurrently. Nothing here touches coordinator internals.
    """

    def __init__(self, write_result: CommandResult | BaseException) -> None:
        """Start with the write result and a default panel snapshot."""
        self.write_result = write_result
        self.read_ok = True
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.snapshot = panel_snapshot()
        self.read_gate: asyncio.Event | None = None
        self.csm_gate: asyncio.Event | None = None
        self.reads_in_flight = 0
        self.max_reads_in_flight = 0
        self.async_execute: AsyncMock = AsyncMock()
        # Per-read controls, consumed in order by area/zone status reads:
        # a gate to hold that read, or an error it raises instead of replying.
        self.read_gates: list[asyncio.Event | None] = []
        self.read_errors: list[BaseException | None] = []
        # Called when a held read is cancelled (entry unload), before it ends.
        self.on_cancel: Callable[[], Awaitable[None]] | None = None
        # Called at the start of each write, as if the panel sent events then.
        self.on_write: Callable[[], Awaitable[None]] | None = None

    def install(self, mock: Any) -> None:
        """Wire this behaviour onto the harness client after setup."""
        mock.get_snapshot.side_effect = lambda: self.snapshot
        mock.is_ready = True
        mock.async_arm_area.side_effect = self.async_arm_area
        mock.async_disarm_area.side_effect = self.async_disarm_area
        mock.async_set_zone_bypass.side_effect = self.async_set_zone_bypass
        mock.async_execute.reset_mock()
        mock.async_execute.side_effect = self._execute
        mock.async_refresh_csm.side_effect = self._refresh_csm
        self.async_execute = mock.async_execute

    async def _write(self, kind: str, **params: Any) -> CommandResult:
        if self.on_write is not None:
            await self.on_write()
        self.calls.append((kind, params))
        if isinstance(self.write_result, BaseException):
            raise self.write_result
        return self.write_result

    async def async_arm_area(self, area_id: int, **params: Any) -> CommandResult:
        """Record an arm write and return or raise the chosen result."""
        return await self._write("arm", area_id=area_id, **params)

    async def async_disarm_area(self, area_id: int, **params: Any) -> CommandResult:
        """Record a disarm write and return or raise the chosen result."""
        return await self._write("disarm", area_id=area_id, **params)

    async def async_set_zone_bypass(self, zone_id: int, **params: Any) -> CommandResult:
        """Record a zone bypass write and return or raise the chosen result."""
        return await self._write("bypass", zone_id=zone_id, **params)

    async def _gated(self, gate: asyncio.Event | None) -> None:
        self.reads_in_flight += 1
        self.max_reads_in_flight = max(self.max_reads_in_flight, self.reads_in_flight)
        try:
            if gate is not None:
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    if self.on_cancel is not None:
                        await self.on_cancel()
                    raise
            # A real read takes a few loop turns, so overlaps are observable.
            for _ in range(3):
                await asyncio.sleep(0)
        finally:
            self.reads_in_flight -= 1

    async def _execute(self, command_key: str, **params: Any) -> Result[Any]:
        self.calls.append((command_key, params))
        gate = self.read_gates.pop(0) if self.read_gates else self.read_gate
        await self._gated(gate)
        error = self.read_errors.pop(0) if self.read_errors else None
        if error is not None:
            raise error
        if not self.read_ok:
            return Result.failure(TimeoutError("read timed out"))
        if command_key == "area_get_status":
            return Result.success({"arm_state": "DISARMED"})
        return Result.success({"zones": []})

    async def _refresh_csm(self) -> None:
        self.calls.append(("csm", {}))
        await self._gated(self.csm_gate)

    def keys(self, kind: set[str]) -> list[str]:
        """Return the recorded call keys that are in kind, in call order."""
        return [key for key, _ in self.calls if key in kind]


def command_result(refresh: bool | None) -> CommandResult:
    """Build a write result whose status_refresh_ok is refresh."""
    return CommandResult(route="test", status_refresh_ok=refresh)


Setup = Callable[[FakeClient], Awaitable[Any]]


@pytest.fixture
def setup(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> Setup:
    """Load the entry, then give its client the FakeClient behaviour."""

    async def _setup(client: FakeClient) -> Any:
        mock_client.snapshot = client.snapshot
        mock_config_entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        client.install(mock_client.client)
        coordinator = mock_config_entry.runtime_data.coordinator
        coordinator.async_set_updated_data = MagicMock(
            wraps=coordinator.async_set_updated_data
        )
        return coordinator

    return _setup


async def settle() -> None:
    """Yield to the event loop ten times so pending callbacks run."""
    for _ in range(10):
        await asyncio.sleep(0)


async def run_command(coordinator: Any, kind: str) -> bool:
    """Send the arm, disarm or bypass command named by kind on area or zone 1."""
    if kind == "arm":
        return bool(await coordinator.async_arm_area(1, ArmMode.ARMED_AWAY, "0123"))
    if kind == "disarm":
        return bool(await coordinator.async_disarm_area(1, "1234"))
    return bool(await coordinator.async_set_zone_bypass(1, bypassed=True, pin="1234"))


_real_sleep = asyncio.sleep


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add the config entry to hass and set it up."""
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def script_connect(
    mock_client: ClientHarness, outcomes: list[Exception | None]
) -> list[str]:
    """
    Script the reconnect attempts after setup: raise each error, None succeeds.

    Once the script is used up, a further attempt waits forever, like a panel
    that stays unreachable, so the loop never spins. Returns a list that
    records "blocked" (and "cancelled" if unload cancels that wait).
    """
    script = list(outcomes)
    marks: list[str] = []

    async def _connect(*_args: object, **_kwargs: object) -> None:
        if script:
            outcome = script.pop(0)
            if outcome is not None:
                raise outcome
            return
        marks.append("blocked")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            marks.append("cancelled")
            raise

    mock_client.client.async_connect.side_effect = _connect
    mock_client.client.wait_ready.return_value = True
    return marks


async def disconnect_link(mock_client: ClientHarness) -> None:
    """Send the panel-disconnected event the hub subscribed to, and let it run."""
    listener = mock_client.client.subscribe.call_args.args[0]
    listener(link_event(connected=False))
    for _ in range(50):
        await _real_sleep(0)


@pytest.fixture
def fast_backoff() -> Iterator[AsyncMock]:
    """Skip the backoff sleeps (no jitter); return the sleep mock."""
    sleep_mock = AsyncMock()
    with (
        patch("custom_components.elke27.reconnect.asyncio.sleep", sleep_mock),
        patch("custom_components.elke27.reconnect.random.uniform", return_value=1.0),
    ):
        yield sleep_mock


@pytest.fixture
def snapshot(snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """
    Pin the HA snapshot extension (snapshots in tests/snapshots/).

    The plugin's own override only wins when pytest registers it after
    syrupy, and that order depends on how the venv was installed. Without
    this, syrupy's default extension looks in tests/__snapshots__/.
    """
    return snapshot.use_extension(HomeAssistantSnapshotExtension)


COMPOSITE_DEVICE_ID = "composite-device-id"


def stage_composite_devices(
    hass: HomeAssistant,
    members: dict[str, set[tuple[str, str]]],
    children: dict[str, set[tuple[str, str]]] | None = None,
) -> dict[str, str]:
    """
    Replace the device registry with devices split from one composite device.

    HA's device registry migration splits a device that several config entries
    shared into one device per entry, each keeping the old id as
    composite_device_id, and a target naming that id still reaches them all.
    ``members`` maps each config entry id to its split device's identifiers.
    ``children`` maps a config entry id to the identifiers of a child of that
    entry's split device, as a 0.2.0 area device. Call this before setup, so the
    integration adopts the staged devices. Returns the device id per entry.
    """
    devices = {
        entry_id: dr.DeviceEntry(
            config_entry_id=entry_id,
            identifiers=identifiers,
            composite_device_id=COMPOSITE_DEVICE_ID,
        )
        for entry_id, identifiers in members.items()
    }
    child_devices = [
        dr.ChildDeviceEntry(
            config_entry_id=entry_id,
            identifiers=identifiers,
            parent_device_id=devices[entry_id].id,
        )
        for entry_id, identifiers in (children or {}).items()
    ]
    mock_device_registry(
        hass,
        {device.id: device for device in devices.values()},
        {child.id: child for child in child_devices},
    )
    return {entry_id: device.id for entry_id, device in devices.items()}
