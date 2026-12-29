# ruff: noqa: S101 -- asserts are the contract under test
"""Tests for the Elke27 config flow (manual path)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, call, create_autospec, patch

from elke27_lib import DiscoveredPanel, LinkKeys
from elke27_lib.client import ClientConfig, Elke27Client
from elke27_lib.errors import (
    E27Timeout,
    Elke27AuthError,
    Elke27ConnectionError,
    Elke27CryptoError,
    Elke27Error,
    Elke27InvalidArgument,
    Elke27LinkRequiredError,
    Elke27LinkSlotsFullError,
    Elke27LinkTimeoutError,
    Elke27ProtocolError,
    Elke27TimeoutError,
    InvalidCredentials,
)
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.elke27.config_flow import (
    CONF_ACCESS_CODE,
    CONF_PANEL,
    CONF_PANEL_INFO,
    CONF_PASSPHRASE,
    CONF_RESCAN,
    CONF_SETUP_METHOD,
    SETUP_METHOD_DISCOVER,
    SETUP_METHOD_MANUAL,
)
from custom_components.elke27.const import (
    CONF_INTEGRATION_ID,
    CONF_LINK_KEYS_JSON,
    CONF_PANEL_MAC,
    DEFAULT_PORT,
    DOMAIN,
)
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import SelectSelector
from tests.conftest import (
    HOST,
    HOST_2,
    INTEGRATION_ID,
    PANEL_MAC,
    PANEL_SERIAL,
    PANEL_SERIAL_2,
    PORT,
    panel_snapshot,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    import probatio

    from homeassistant.core import HomeAssistant

ACCESS_CODE = "908172"
PASSPHRASE = "secret-passphrase"
LINK_KEYS = LinkKeys(tempkey_hex="aa", linkkey_hex="bb", linkhmac_hex="cc")


@pytest.fixture
def create_client() -> Generator[MagicMock]:
    """Patch the config flow's client factory; every call returns one mock client."""
    client: Any = create_autospec(Elke27Client, instance=True)
    client.async_link.return_value = LINK_KEYS
    client.wait_ready.return_value = True
    client.get_snapshot.return_value = panel_snapshot()
    with patch(
        "custom_components.elke27.config_flow._create_client", return_value=client
    ) as factory:
        yield factory


@pytest.fixture
async def flow_client(
    hass: HomeAssistant, create_client: MagicMock
) -> AsyncGenerator[Any]:
    """Patch the identity and entry setup, and return the config flow's client."""
    with (
        patch(
            "custom_components.elke27.config_flow.generate_integration_id",
            return_value=INTEGRATION_ID,
        ),
        patch("custom_components.elke27.async_setup_entry", return_value=True),
    ):
        yield create_client.return_value
        await hass.async_block_till_done()


async def _start_manual(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SETUP_METHOD: SETUP_METHOD_MANUAL}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual"
    return result


RAW_MAC = "AABBCC112233"
FORMATTED_RAW_MAC = "aa:bb:cc:11:22:33"


async def test_manual_create_normalizes_mac_unique_id(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Create stores a formatted MAC unique_id even when the panel reports raw MAC."""
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(snapshot.panel, mac=RAW_MAC),
    )
    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == FORMATTED_RAW_MAC


async def test_reauth_accepts_formatted_mac_when_panel_reports_raw_mac(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Reauth matches when the entry MAC is formatted and the panel returns raw MAC."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Panel",
        unique_id=FORMATTED_RAW_MAC,
        data={
            CONF_HOST: HOST,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS.to_json(),
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
    )
    mock_config_entry.add_to_hass(hass)
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(snapshot.panel, mac=RAW_MAC.upper()),
    )
    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"


async def test_manual_create_uses_panel_serial_unique_id_when_no_mac(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """No-MAC panels use panel hardware serial as the config entry unique_id."""
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(snapshot.panel, mac=None, serial=PANEL_SERIAL),
    )
    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == PANEL_SERIAL


async def test_two_macless_panels_with_different_serials_can_be_added(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Two MAC-less panels with different panel serials are separate config entries."""
    snapshot_a = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot_a,
        panel=dataclasses.replace(snapshot_a.panel, mac=None, serial=PANEL_SERIAL),
    )
    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == PANEL_SERIAL

    snapshot_b = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot_b,
        panel=dataclasses.replace(snapshot_b.panel, mac=None, serial=PANEL_SERIAL_2),
    )
    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: HOST_2,
            CONF_ACCESS_CODE: ACCESS_CODE,
            CONF_PASSPHRASE: PASSPHRASE,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == PANEL_SERIAL_2
    assert sorted(
        entry.unique_id for entry in hass.config_entries.async_entries(DOMAIN)
    ) == [PANEL_SERIAL, PANEL_SERIAL_2]


async def test_two_macless_panels_without_serial_at_different_hosts(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """MAC-less panels without serial dedupe on host:port only (both can be added)."""
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(snapshot.panel, mac=None, serial=None),
    )
    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id is None

    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: HOST_2,
            CONF_ACCESS_CODE: ACCESS_CODE,
            CONF_PASSPHRASE: PASSPHRASE,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id is None
    assert sorted(
        entry.data[CONF_HOST] for entry in hass.config_entries.async_entries(DOMAIN)
    ) == [HOST, HOST_2]


async def test_reauth_succeeds_when_entry_unique_id_is_none_no_mac_panel(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Legacy entries with unique_id unset reauth and receive the panel serial."""
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(snapshot.panel, mac=None, serial=PANEL_SERIAL),
    )
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Panel",
        unique_id=None,
        data={
            CONF_HOST: HOST,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS.to_json(),
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
    )
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.unique_id == PANEL_SERIAL
    issues = ir.async_get(hass).issues
    assert not any(
        issue.translation_key == "duplicate_unique_id"
        for issue in issues.values()
        if issue.domain == DOMAIN
    )


async def test_reauth_legacy_none_backfill_clears_duplicate_unique_id_repair(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Successful reauth backfill removes a stale duplicate_unique_id repair."""
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(snapshot.panel, mac=None, serial=PANEL_SERIAL),
    )
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Panel",
        unique_id=None,
        data={
            CONF_HOST: HOST,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS.to_json(),
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
    )
    mock_config_entry.add_to_hass(hass)
    issue_id = f"duplicate_unique_id_{mock_config_entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="duplicate_unique_id",
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.unique_id == PANEL_SERIAL
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_reauth_legacy_none_skips_unique_id_when_identity_is_taken(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Reauth still relinks but does not steal another entry's panel unique_id."""
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(snapshot.panel, mac=None, serial=PANEL_SERIAL),
    )
    owner = MockConfigEntry(
        domain=DOMAIN,
        title="Owner Panel",
        unique_id=PANEL_SERIAL,
        data={
            CONF_HOST: HOST,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS.to_json(),
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
    )
    owner.add_to_hass(hass)
    legacy = MockConfigEntry(
        domain=DOMAIN,
        title="Legacy Panel",
        unique_id=None,
        data={
            CONF_HOST: HOST_2,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS.to_json(),
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
        options={
            CONF_PANEL_INFO: dataclasses.asdict(
                dataclasses.replace(snapshot.panel, mac=None, serial=PANEL_SERIAL)
            )
        },
    )
    legacy.add_to_hass(hass)
    result = await legacy.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert legacy.unique_id is None
    assert owner.unique_id == PANEL_SERIAL
    issue_id = f"duplicate_unique_id_{legacy.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "duplicate_unique_id"


async def test_reauth_legacy_none_accepts_live_mac_when_stored_panel_had_no_mac(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Reauth succeeds when stored panel_info had no MAC but live reports one."""
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = snapshot
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Panel",
        unique_id=None,
        data={
            CONF_HOST: HOST,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS.to_json(),
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
        options={
            CONF_PANEL_INFO: dataclasses.asdict(
                dataclasses.replace(snapshot.panel, mac=None, serial=PANEL_SERIAL)
            )
        },
    )
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.unique_id == PANEL_MAC


async def test_reauth_legacy_none_matches_stored_panel_info(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Legacy reauth succeeds when live panel identity matches stored panel_info."""
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = snapshot
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Panel",
        unique_id=None,
        data={
            CONF_HOST: HOST,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS.to_json(),
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
        options={CONF_PANEL_INFO: dataclasses.asdict(snapshot.panel)},
    )
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.unique_id == PANEL_MAC


async def test_reauth_legacy_none_rejects_mismatched_stored_panel_info(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Legacy reauth aborts when live panel identity differs from stored panel_info."""
    snapshot = panel_snapshot()
    other = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(
            snapshot.panel,
            mac="66:77:88:99:aa:bb",
            serial="other-panel-serial",
        ),
    )
    flow_client.get_snapshot.return_value = other
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Panel",
        unique_id=None,
        data={
            CONF_HOST: HOST,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS.to_json(),
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
        options={CONF_PANEL_INFO: dataclasses.asdict(snapshot.panel)},
    )
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_panel"
    assert mock_config_entry.unique_id is None


@pytest.mark.usefixtures("flow_client")
async def test_manual_aborts_same_mac_at_different_host(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Re-adding the same MAC panel at a new address aborts already_configured."""
    mock_config_entry.add_to_hass(hass)
    other_host = "192.0.2.99"
    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: other_host,
            CONF_ACCESS_CODE: ACCESS_CODE,
            CONF_PASSPHRASE: PASSPHRASE,
        },
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_manual_aborts_already_configured_legacy_none_unique_id_no_mac(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Re-adding a no-MAC panel with a legacy entry aborts already_configured."""
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(snapshot.panel, mac=None, serial=PANEL_SERIAL),
    )
    legacy = MockConfigEntry(
        domain=DOMAIN,
        title="Legacy Panel",
        unique_id=None,
        data={
            CONF_HOST: HOST,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS.to_json(),
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
    )
    legacy.add_to_hass(hass)
    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_manual_creates_entry_without_storing_codes(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Manual setup links, creates the entry, and never stores the codes."""
    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Test Panel"
    data = result["data"]
    assert data[CONF_HOST] == HOST
    assert data[CONF_PORT] == PORT
    assert data[CONF_LINK_KEYS_JSON] == LINK_KEYS.to_json()
    assert data[CONF_INTEGRATION_ID] == INTEGRATION_ID
    assert result["result"].unique_id == PANEL_MAC
    stored = repr(data) + repr(result["options"])
    assert ACCESS_CODE not in stored
    assert PASSPHRASE not in stored
    flow_client.async_disconnect.assert_awaited_once()


def _link_slots_full() -> Elke27LinkSlotsFullError:
    """Build the error elke27 raises when the panel's client-link table is full."""
    return Elke27LinkSlotsFullError()


def _link_timeout() -> Elke27LinkTimeoutError:
    """Build the error elke27 0.7.0 raises when the panel never answers the link."""
    return Elke27LinkTimeoutError("Link timed out.", phase="link", total_timeout_s=15.0)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (InvalidCredentials("bad"), "invalid_auth"),
        (Elke27CryptoError("bad crypto"), "invalid_auth"),
        (Elke27ConnectionError("down"), "cannot_connect"),
        (Elke27LinkRequiredError("relink"), "link_required"),
        (Elke27ProtocolError("other"), "unknown"),
        (_link_slots_full(), "no_link_slots"),
    ],
)
async def test_manual_errors_then_recover(
    hass: HomeAssistant, flow_client: Any, error: Exception, reason: str
) -> None:
    """Link errors show on the form and the user can try again."""
    result = await _start_manual(hass)
    flow_client.async_link.side_effect = error
    user_input = {
        CONF_HOST: HOST,
        CONF_ACCESS_CODE: ACCESS_CODE,
        CONF_PASSPHRASE: PASSPHRASE,
    }
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": reason}
    flow_client.async_disconnect.assert_awaited()

    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    "error",
    [OSError("unreachable"), TimeoutError("slow"), E27Timeout("raw timeout")],
)
async def test_manual_cannot_connect_os_timeout_errors(
    hass: HomeAssistant, flow_client: Any, error: Exception
) -> None:
    """OS, timeout and raw E27 errors show cannot_connect."""
    result = await _start_manual(hass)
    flow_client.async_link.side_effect = error
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    flow_client.async_disconnect.assert_awaited()


async def test_manual_not_ready(hass: HomeAssistant, flow_client: Any) -> None:
    """A panel that never becomes ready shows cannot_connect."""
    flow_client.wait_ready.return_value = False
    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_manual_aborts_when_host_configured(
    hass: HomeAssistant, flow_client: Any, mock_config_entry: MockConfigEntry
) -> None:
    """A host that is already configured aborts before linking."""
    mock_config_entry.add_to_hass(hass)
    result = await _start_manual(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    flow_client.async_link.assert_not_awaited()


async def test_manual_auth_error_is_invalid_auth(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """elke27 maps rejected credentials to Elke27AuthError: show invalid_auth."""
    result = await _start_manual(hass)
    flow_client.async_link.side_effect = Elke27AuthError("rejected")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["errors"] == {"base": "invalid_auth"}


async def test_reauth_crypto_error_is_invalid_auth(
    hass: HomeAssistant, flow_client: Any, mock_config_entry: MockConfigEntry
) -> None:
    """Elke27CryptoError during reauth shows invalid_auth, not unknown."""
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    flow_client.async_link.side_effect = Elke27CryptoError("link invalid")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_reauth_relinks_same_panel(
    hass: HomeAssistant, flow_client: Any, mock_config_entry: MockConfigEntry
) -> None:
    """Reauth relinks with the stored integration serial and reloads the entry."""
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    flow_client.async_link.side_effect = Elke27AuthError("rejected")
    user_input = {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}

    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.data[CONF_LINK_KEYS_JSON] == LINK_KEYS.to_json()
    assert mock_config_entry.data[CONF_INTEGRATION_ID] == INTEGRATION_ID
    assert mock_config_entry.data[CONF_HOST] == HOST
    assert ACCESS_CODE not in repr(mock_config_entry.data)
    link_kwargs = flow_client.async_link.await_args.kwargs
    assert link_kwargs["host"] == HOST


async def test_reauth_succeeds_when_entry_unique_id_is_panel_serial(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Reauth accepts the panel when the entry was keyed by panel hardware serial."""
    snapshot = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        snapshot,
        panel=dataclasses.replace(snapshot.panel, mac=None, serial=PANEL_SERIAL),
    )
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Panel",
        unique_id=PANEL_SERIAL,
        data={
            CONF_HOST: HOST,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS.to_json(),
            CONF_INTEGRATION_ID: INTEGRATION_ID,
        },
    )
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.unique_id == PANEL_SERIAL
    flow_client.async_link.assert_awaited_once()


async def test_reauth_rejects_different_panel(
    hass: HomeAssistant, flow_client: Any, mock_config_entry: MockConfigEntry
) -> None:
    """Reauth that links a different panel aborts and leaves the entry alone."""
    mock_config_entry.add_to_hass(hass)
    old_data = dict(mock_config_entry.data)
    other = panel_snapshot()
    flow_client.get_snapshot.return_value = dataclasses.replace(
        other, panel=dataclasses.replace(other.panel, mac="66:77:88:99:aa:bb")
    )
    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_panel"
    assert dict(mock_config_entry.data) == old_data


def _panel_select(schema: probatio.Schema) -> SelectSelector:
    for marker, field in schema.schema.items():
        if marker.schema == CONF_PANEL:
            assert isinstance(field, SelectSelector)
            return field
    msg = "panel select missing from discovery schema"
    raise AssertionError(msg)


async def test_discovery_panel_select_rescan_and_dynamic_labels(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Rescan uses a translated label; panel rows keep host/name labels."""
    panel_a = DiscoveredPanel(
        host="192.0.2.20",
        port=2101,
        panel_name="Kitchen",
        panel_mac="00:00:5e:00:53:10",
    )
    panel_b = DiscoveredPanel(
        host="192.0.2.21", port=2101, panel_name="Garage", panel_mac="00:00:5e:00:53:11"
    )
    flow_client.async_discover.side_effect = [[panel_a, panel_b]]
    result = await _start_discover(hass)
    panel_select = _panel_select(result["data_schema"])
    select_cfg = panel_select.config.get("select", panel_select.config)
    assert "translation_key" not in select_cfg
    options = select_cfg["options"]
    assert options[0] == {"value": "rescan", "label": "Rescan for panels"}
    assert options[0]["value"] == CONF_RESCAN
    assert options[1]["value"] == "0"
    assert "Kitchen" in options[1]["label"]
    assert "192.0.2.20" in options[1]["label"]
    assert options[2]["value"] == "1"
    assert "Garage" in options[2]["label"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "0"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == "192.0.2.20"


async def test_manual_flow_sends_generated_integration_id_as_sn(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """The flow-generated ID is stored and sent as the client sn when linking."""
    with patch(
        "custom_components.elke27.config_flow.generate_integration_id",
        return_value="314159265358",
    ):
        result = await _start_manual(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: HOST,
                CONF_ACCESS_CODE: ACCESS_CODE,
                CONF_PASSPHRASE: PASSPHRASE,
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_INTEGRATION_ID] == "314159265358"
    assert "integration_serial" not in result["data"]
    identity = flow_client.async_link.await_args.kwargs["client_identity"]
    assert identity == {"mn": "222", "sn": "314159265358"}


async def test_reauth_keeps_existing_integration_id(
    hass: HomeAssistant, flow_client: Any, mock_config_entry: MockConfigEntry
) -> None:
    """Reauth reuses the entry's integration ID; it never generates a new one."""
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    with patch(
        "custom_components.elke27.config_flow.generate_integration_id",
        return_value="999999999999",
    ) as gen:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
        )
    assert result["reason"] == "reauth_successful"
    gen.assert_not_called()
    assert mock_config_entry.data[CONF_INTEGRATION_ID] == INTEGRATION_ID
    identity = flow_client.async_link.await_args.kwargs["client_identity"]
    assert identity["sn"] == INTEGRATION_ID


async def test_retry_after_failure_reuses_integration_id(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """A retried link in the same flow sends the same sn (no orphaned identity)."""
    with patch(
        "custom_components.elke27.config_flow.generate_integration_id",
        side_effect=["314159265358", "271828182845"],
    ) as gen:
        result = await _start_manual(hass)
        user_input = {
            CONF_HOST: HOST,
            CONF_ACCESS_CODE: ACCESS_CODE,
            CONF_PASSPHRASE: PASSPHRASE,
        }
        flow_client.wait_ready.return_value = False
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )
        assert result["errors"] == {"base": "cannot_connect"}
        flow_client.wait_ready.return_value = True
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_INTEGRATION_ID] == "314159265358"
    gen.assert_called_once()
    sns = [
        c.kwargs["client_identity"]["sn"]
        for c in flow_client.async_link.await_args_list
    ]
    assert sns == ["314159265358", "314159265358"]


def _schema_field_names(schema: probatio.Schema) -> set[str]:
    return {marker.schema for marker in schema.schema}


async def test_discover_empty_scan_redirects_to_manual_host(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Empty discovery skips credential-only discover and opens manual host setup."""
    flow_client.async_discover.side_effect = [[]]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SETUP_METHOD: SETUP_METHOD_DISCOVER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual"
    assert result["errors"] == {"base": "no_panels_found"}
    field_names = _schema_field_names(result["data_schema"])
    assert CONF_HOST in field_names
    assert CONF_PANEL not in field_names
    flow_client.async_link.assert_not_awaited()

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_discover_rescan_still_empty_redirects_to_manual(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Empty rescan opens manual setup and linking there can create the entry."""
    flow_client.async_discover.side_effect = [list(_panels()), []]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SETUP_METHOD: SETUP_METHOD_DISCOVER}
    )
    assert result["step_id"] == "discover"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: CONF_RESCAN}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual"
    assert result["errors"] == {"base": "no_panels_found"}
    flow_client.async_link.assert_not_awaited()

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST
    flow_client.async_link.assert_awaited_once()


async def test_discover_no_link_slots(hass: HomeAssistant, flow_client: Any) -> None:
    """The discovery step shows no_link_slots, then a retry creates the entry."""
    panel = DiscoveredPanel(
        host=HOST, port=PORT, panel_name="E27", panel_mac="00:00:5e:00:53:00"
    )
    flow_client.async_discover.side_effect = [[panel]]
    flow_client.async_link.side_effect = _link_slots_full()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SETUP_METHOD: "discover"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "link"
    assert result["errors"] == {"base": "no_link_slots"}

    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_reauth_no_link_slots(
    hass: HomeAssistant, flow_client: Any, mock_config_entry: MockConfigEntry
) -> None:
    """Relink (reauth) shows no_link_slots, then a retry succeeds."""
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    flow_client.async_link.side_effect = _link_slots_full()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "no_link_slots"}

    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"


async def _finish_reauth(hass: HomeAssistant, flow_client: Any, flow_id: str) -> None:
    flow_client.async_link.side_effect = None
    flow_client.wait_ready.return_value = True
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"


def _suggested_value(schema: probatio.Schema, name: str) -> Any:
    for key in schema.schema:
        if key == name:
            return (key.description or {}).get("suggested_value")
    raise AssertionError(name)


@pytest.mark.parametrize(
    ("side_effect", "error", "reason"),
    [
        (Elke27AuthError("rejected"), "invalid_auth", "panel rejected the credentials"),
        (
            Elke27TimeoutError("slow"),
            "cannot_connect",
            "timed out waiting for the panel",
        ),
        (TimeoutError(), "cannot_connect", "timed out waiting for the panel"),
        (
            _link_timeout(),
            "cannot_connect",
            "timed out waiting for the panel",
        ),
        (Elke27ConnectionError("refused"), "cannot_connect", "connection error"),
        (OSError("unreachable"), "cannot_connect", "connection error"),
        (Elke27LinkRequiredError("link"), "link_required", "panel requires a new link"),
    ],
)
async def test_reauth_failure_logs_reason_and_keeps_access_code(
    hass: HomeAssistant,
    flow_client: Any,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    side_effect: BaseException,
    error: str,
    reason: str,
) -> None:
    """A failed relink logs one reason line and re-shows the access code."""
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    flow_client.async_link.side_effect = side_effect
    caplog.clear()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    schema = result["data_schema"]
    assert _suggested_value(schema, CONF_ACCESS_CODE) == ACCESS_CODE
    assert _suggested_value(schema, CONF_PASSPHRASE) is None
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == "custom_components.elke27.config_flow"
    ]
    assert lines == [f"Elke27 link (reauth_confirm) failed: {reason}"]
    assert all(
        r.levelname == "WARNING"
        for r in caplog.records
        if r.name.startswith("custom_components.elke27")
    )
    assert ACCESS_CODE not in caplog.text
    assert PASSPHRASE not in caplog.text
    await _finish_reauth(hass, flow_client, result["flow_id"])


async def test_reauth_not_ready_logs_reason(
    hass: HomeAssistant,
    flow_client: Any,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A relink whose session never becomes ready logs why."""
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    flow_client.wait_ready.return_value = False
    caplog.clear()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert _suggested_value(result["data_schema"], CONF_ACCESS_CODE) == ACCESS_CODE
    assert [
        r.getMessage()
        for r in caplog.records
        if r.name == "custom_components.elke27.config_flow"
    ] == ["Elke27 link (reauth_confirm) failed: panel did not become ready"]
    await _finish_reauth(hass, flow_client, result["flow_id"])


@pytest.mark.usefixtures("flow_client")
async def test_reauth_success_logs_no_warning(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A successful relink logs no link-failure warning."""
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    caplog.clear()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.ABORT
    assert "Elke27 link" not in caplog.text


@pytest.mark.parametrize(
    "side_effect",
    [
        Elke27ProtocolError("panel 10.0.0.9:2101 said no"),
        Elke27InvalidArgument("client identity rejected for 10.0.0.9"),
    ],
)
async def test_reauth_unexpected_error_logs_type_only(
    hass: HomeAssistant,
    flow_client: Any,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    side_effect: BaseException,
) -> None:
    """The fallback branch logs only the exception type, never its message."""
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    flow_client.async_link.side_effect = side_effect
    caplog.clear()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    records = [
        r for r in caplog.records if r.name == "custom_components.elke27.config_flow"
    ]
    assert [r.getMessage() for r in records] == [
        f"Elke27 link (reauth_confirm) failed: {type(side_effect).__name__}"
    ]
    assert records[0].levelname == "WARNING"
    assert "10.0.0.9" not in caplog.text
    assert ACCESS_CODE not in caplog.text
    assert PASSPHRASE not in caplog.text
    await _finish_reauth(hass, flow_client, result["flow_id"])


STEP_SCHEMA_FIELDS = {
    "link": {CONF_ACCESS_CODE, CONF_PASSPHRASE},
    "discover": {CONF_PANEL},
}
MANUAL_FAILURES = [
    (Elke27AuthError("rejected"), "invalid_auth"),
    (Elke27TimeoutError("slow"), "cannot_connect"),
    (TimeoutError(), "cannot_connect"),
    (_link_timeout(), "cannot_connect"),
    (OSError("unreachable"), "cannot_connect"),
    (Elke27LinkRequiredError("link"), "link_required"),
    (_link_slots_full(), "no_link_slots"),
    (Elke27ProtocolError("odd"), "unknown"),
]


def _panels() -> tuple[DiscoveredPanel, DiscoveredPanel]:
    return (
        DiscoveredPanel(
            host=HOST, port=PORT, panel_name="Kitchen", panel_mac="00:00:5e:00:53:00"
        ),
        DiscoveredPanel(
            host=HOST_2, port=PORT, panel_name="Garage", panel_mac="00:00:5e:00:53:01"
        ),
    )


async def _start_discover(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SETUP_METHOD: SETUP_METHOD_DISCOVER}
    )


async def _pick_and_link(
    hass: HomeAssistant, flow_id: str, choice: str | None
) -> dict[str, Any]:
    if choice is not None:
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_PANEL: choice}
        )
        assert result["step_id"] == "link"
    return await hass.config_entries.flow.async_configure(
        flow_id, {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    )


def _add_entry_at(hass: HomeAssistant, host: str) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: host, CONF_PORT: PORT},
        unique_id=f"existing-{host}",
    ).add_to_hass(hass)


@pytest.mark.parametrize(("side_effect", "error"), MANUAL_FAILURES)
async def test_manual_link_failure_keeps_host_and_access_code(
    hass: HomeAssistant, flow_client: Any, side_effect: BaseException, error: str
) -> None:
    """A failed manual link re-shows the typed host and access code only."""
    result = await _start_manual(hass)
    flow_client.async_link.side_effect = side_effect
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual"
    assert result["errors"] == {"base": error}
    schema = result["data_schema"]
    assert _suggested_value(schema, CONF_HOST) == HOST
    assert _suggested_value(schema, CONF_ACCESS_CODE) == ACCESS_CODE
    assert _suggested_value(schema, CONF_PASSPHRASE) is None
    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST


async def test_manual_not_ready_keeps_host_and_access_code(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """A panel that never becomes ready re-shows the typed host and access code."""
    result = await _start_manual(hass)
    flow_client.wait_ready.return_value = False
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual"
    assert result["errors"] == {"base": "cannot_connect"}
    schema = result["data_schema"]
    assert _suggested_value(schema, CONF_HOST) == HOST
    assert _suggested_value(schema, CONF_ACCESS_CODE) == ACCESS_CODE
    assert _suggested_value(schema, CONF_PASSPHRASE) is None
    flow_client.wait_ready.return_value = True
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST


@pytest.mark.parametrize(
    "typed_host", ["192.0.2.10", "elk.example.test", "2001:db8::10"]
)
async def test_manual_kept_host_is_verbatim(
    hass: HomeAssistant, flow_client: Any, typed_host: str
) -> None:
    """The host is kept exactly as typed."""
    result = await _start_manual(hass)
    flow_client.async_link.side_effect = Elke27AuthError("rejected")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: typed_host,
            CONF_ACCESS_CODE: ACCESS_CODE,
            CONF_PASSPHRASE: PASSPHRASE,
        },
    )
    assert _suggested_value(result["data_schema"], CONF_HOST) == typed_host
    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: typed_host,
            CONF_ACCESS_CODE: ACCESS_CODE,
            CONF_PASSPHRASE: PASSPHRASE,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == typed_host


async def test_manual_retry_with_edited_host_links_new_host(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Editing the kept host before retrying links the edited host."""
    result = await _start_manual(hass)
    flow_client.async_link.side_effect = Elke27AuthError("rejected")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: HOST_2,
            CONF_ACCESS_CODE: ACCESS_CODE,
            CONF_PASSPHRASE: PASSPHRASE,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert flow_client.async_link.await_args.kwargs["host"] == HOST_2
    assert flow_client.async_link.await_args.kwargs["port"] == PORT
    assert result["data"][CONF_HOST] == HOST_2


async def test_manual_retry_with_configured_host_aborts_before_link(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """A retry with a host that already has an entry aborts without linking."""
    _add_entry_at(hass, HOST_2)
    result = await _start_manual(hass)
    flow_client.async_link.side_effect = Elke27AuthError("rejected")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: HOST_2,
            CONF_ACCESS_CODE: ACCESS_CODE,
            CONF_PASSPHRASE: PASSPHRASE,
        },
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    flow_client.async_link.assert_awaited_once()


async def test_manual_form_has_no_port_field_and_links_default_port(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """The manual form has host and credentials only, and links on port 2101."""
    result = await _start_manual(hass)
    flow_client.async_link.side_effect = Elke27AuthError("rejected")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert _schema_field_names(result["data_schema"]) == {
        CONF_HOST,
        CONF_ACCESS_CODE,
        CONF_PASSPHRASE,
    }
    assert flow_client.async_link.await_args.kwargs["port"] == DEFAULT_PORT
    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PORT] == DEFAULT_PORT


async def test_discover_multi_first_form_is_panel_select_only(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """With several panels the first form is the panel select, with no credentials."""
    flow_client.async_discover.side_effect = [list(_panels())]
    result = await _start_discover(hass)
    assert result["step_id"] == "discover"
    assert _schema_field_names(result["data_schema"]) == {CONF_PANEL}
    options = [
        option["value"]
        for option in _panel_select(result["data_schema"]).config["options"]
    ]
    assert options == [CONF_RESCAN, "0", "1"]
    with pytest.raises(InvalidData, match="Schema validation failed at 'access_code'"):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PANEL: CONF_RESCAN, CONF_ACCESS_CODE: ""}
        )
    flow_client.async_link.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "0"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST


async def test_discover_multi_rescan_needs_no_credentials(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Choosing Rescan alone scans again and shows the panel select."""
    flow_client.async_discover.side_effect = [list(_panels()), list(_panels())]
    result = await _start_discover(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: CONF_RESCAN}
    )
    assert flow_client.async_discover.await_args_list == [call(), call()]
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discover"
    assert not result["errors"]
    assert _schema_field_names(result["data_schema"]) == {CONF_PANEL}
    flow_client.async_link.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "0"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST


async def test_discover_multi_pick_panel_shows_link_step_then_links(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Picking a panel opens the link step, and the credentials link that panel."""
    flow_client.async_discover.side_effect = [list(_panels())]
    result = await _start_discover(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "1"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "link"
    assert _schema_field_names(result["data_schema"]) == STEP_SCHEMA_FIELDS["link"]
    flow_client.async_link.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    flow_client.async_link.assert_awaited_once()
    assert flow_client.async_link.await_args.kwargs["host"] == HOST_2
    assert flow_client.async_link.await_args.kwargs["port"] == PORT
    assert result["data"][CONF_HOST] == HOST_2
    assert result["result"].unique_id == "00:00:5e:00:53:01"


async def test_discover_multi_pick_configured_panel_aborts_before_link_form(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Picking an already configured panel aborts before the credentials form."""
    _add_entry_at(hass, HOST_2)
    flow_client.async_discover.side_effect = [list(_panels())]
    result = await _start_discover(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "1"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    flow_client.async_link.assert_not_awaited()


async def test_discover_single_configured_panel_aborts_before_link_form(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """A single discovered panel that already has an entry aborts before the form."""
    _add_entry_at(hass, HOST)
    flow_client.async_discover.side_effect = [[_panels()[0]]]
    result = await _start_discover(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    flow_client.async_link.assert_not_awaited()


async def test_link_submit_rechecks_configured_panel(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """A panel added by another flow while the link form is open aborts on submit."""
    flow_client.async_discover.side_effect = [list(_panels())]
    result = await _start_discover(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "1"}
    )
    assert result["step_id"] == "link"
    _add_entry_at(hass, HOST_2)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    flow_client.async_link.assert_not_awaited()


@pytest.mark.parametrize(
    "partial",
    [
        {CONF_ACCESS_CODE: ACCESS_CODE},
        {CONF_PASSPHRASE: PASSPHRASE},
        {},
    ],
    ids=["no passphrase", "no access code", "neither"],
)
async def test_link_step_rejects_missing_credentials(
    hass: HomeAssistant, flow_client: Any, partial: dict[str, str]
) -> None:
    """The link step still requires both credentials, and a full submit then links."""
    flow_client.async_discover.side_effect = [list(_panels())]
    result = await _start_discover(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "1"}
    )
    with pytest.raises(
        InvalidData, match=r"Schema validation failed at '(access_code|passphrase)'"
    ):
        await hass.config_entries.flow.async_configure(result["flow_id"], partial)
    flow_client.async_link.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert flow_client.async_link.await_args.kwargs["host"] == HOST_2


@pytest.mark.parametrize(
    ("blank", "typed"),
    [
        ({CONF_ACCESS_CODE: ""}, {CONF_PASSPHRASE: PASSPHRASE}),
        ({CONF_PASSPHRASE: ""}, {CONF_ACCESS_CODE: ACCESS_CODE}),
    ],
    ids=["blank access code", "blank passphrase"],
)
async def test_link_step_blank_credentials_are_unknown_without_io(
    hass: HomeAssistant,
    flow_client: Any,
    blank: dict[str, str],
    typed: dict[str, str],
) -> None:
    """A blank credential is refused by the real client before any network I/O."""
    flow_client.async_link.side_effect = Elke27Client(ClientConfig()).async_link
    flow_client.async_discover.side_effect = [list(_panels())]
    result = await _start_discover(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "1"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**typed, **blank}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "link"
    assert result["errors"] == {"base": "unknown"}
    assert _suggested_value(result["data_schema"], CONF_PASSPHRASE) is None
    if CONF_ACCESS_CODE in typed:
        assert _suggested_value(result["data_schema"], CONF_ACCESS_CODE) == ACCESS_CODE
    flow_client.async_connect.assert_not_awaited()
    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST_2


async def test_link_step_failure_reshows_link_keeping_access_code(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """A failed discover link re-shows the link step, never the select."""
    flow_client.async_discover.side_effect = [list(_panels())]
    result = await _start_discover(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "1"}
    )
    flow_client.async_link.side_effect = InvalidCredentials("bad")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "link"
    assert result["errors"] == {"base": "invalid_auth"}
    assert _schema_field_names(result["data_schema"]) == STEP_SCHEMA_FIELDS["link"]
    assert _suggested_value(result["data_schema"], CONF_ACCESS_CODE) == ACCESS_CODE
    assert _suggested_value(result["data_schema"], CONF_PASSPHRASE) is None
    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert flow_client.async_link.await_args.kwargs["host"] == HOST_2


@pytest.mark.parametrize(
    "rescanned_host", [HOST_2, "192.0.2.99"], ids=["no change", "changed host"]
)
async def test_discover_multi_rescan_results(
    hass: HomeAssistant, flow_client: Any, rescanned_host: str
) -> None:
    """A rescan shows the new scan, and the pick then links the rescanned address."""
    panel_a, panel_b = _panels()
    moved = DiscoveredPanel(
        host=rescanned_host, port=PORT, panel_name="Garage", panel_mac=panel_b.panel_mac
    )
    flow_client.async_discover.side_effect = [[panel_a, panel_b], [panel_a, moved]]
    result = await _start_discover(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: CONF_RESCAN}
    )
    labels = [
        option["label"]
        for option in _panel_select(result["data_schema"]).config["options"]
    ]
    assert any(rescanned_host in label for label in labels)
    flow_client.async_link.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "1"}
    )
    assert result["step_id"] == "link"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert flow_client.async_link.await_args.kwargs["host"] == rescanned_host


async def test_reauth_still_requires_credentials(
    hass: HomeAssistant, flow_client: Any, mock_config_entry: MockConfigEntry
) -> None:
    """Reauth keeps both credentials required."""
    mock_config_entry.add_to_hass(hass)
    reauth = await mock_config_entry.start_reauth_flow(hass)
    with pytest.raises(InvalidData, match="Schema validation failed at 'passphrase'"):
        await hass.config_entries.flow.async_configure(
            reauth["flow_id"], {CONF_ACCESS_CODE: ACCESS_CODE}
        )
    flow_client.async_link.assert_not_awaited()
    await _finish_reauth(hass, flow_client, reauth["flow_id"])


async def test_single_panel_link_step_still_requires_credentials(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """The single-panel link step keeps both credentials required."""
    flow_client.async_discover.side_effect = [[_panels()[1]]]
    result = await _start_discover(hass)
    assert result["step_id"] == "link"
    with pytest.raises(InvalidData, match="Schema validation failed at 'access_code'"):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSPHRASE: PASSPHRASE}
        )
    flow_client.async_link.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST_2


async def test_discover_pick_of_panel_without_host_opens_manual(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """A discovered panel with no host sends the user to manual setup."""
    no_host = DiscoveredPanel(host="", port=PORT, panel_name="Odd")
    flow_client.async_discover.side_effect = [[_panels()[0], no_host]]
    result = await _start_discover(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: "1"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual"
    assert result["errors"] == {"base": "no_panels_found"}
    flow_client.async_link.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST


def _step_block(path: Path, step: str) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))["config"]["step"][step]


def test_config_flow_strings_link_and_discover_blocks() -> None:
    """The link and discover strings match in both files; discover has no secrets."""
    component = Path(__file__).resolve().parents[1] / "custom_components" / "elke27"
    strings = component / "strings.json"
    english = component / "translations" / "en.json"
    assert _step_block(strings, "link") == _step_block(english, "link")
    assert set(_step_block(strings, "link")["data"]) == STEP_SCHEMA_FIELDS["link"]
    discover = _step_block(strings, "discover")
    assert discover == _step_block(english, "discover")
    assert set(discover["data"]) == STEP_SCHEMA_FIELDS["discover"]
    assert set(discover["data_description"]) == STEP_SCHEMA_FIELDS["discover"]
    description = discover["description"].lower()
    assert not any(
        word in description for word in ("credential", "access code", "passphrase")
    )
    errors = {
        path: set(json.loads(path.read_text(encoding="utf-8"))["config"]["error"])
        for path in (strings, english)
    }
    expected = {
        "cannot_connect",
        "invalid_auth",
        "link_required",
        "no_link_slots",
        "no_panels_found",
        "unknown",
    }
    assert errors == {strings: expected, english: expected}


async def test_discover_single_panel_without_host_opens_manual(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """A single discovered panel with no host sends the user to manual setup."""
    no_host = DiscoveredPanel(host="", port=PORT, panel_name="Odd")
    flow_client.async_discover.side_effect = [[no_host]]
    result = await _start_discover(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual"
    assert result["errors"] == {"base": "no_panels_found"}
    flow_client.async_link.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST


async def test_discover_uses_public_async_discover(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Discovery runs through the client's public async_discover, with no disconnect."""
    flow_client.async_discover.side_effect = [list(_panels())]
    result = await _start_discover(hass)
    assert result["step_id"] == "discover"
    flow_client.async_discover.assert_awaited_once_with()
    flow_client.async_disconnect.assert_not_awaited()
    labels = [
        option["label"]
        for option in _panel_select(result["data_schema"]).config["options"][1:]
    ]
    assert labels == [
        f"Kitchen (00:00:5e:00:53:00, {HOST})",
        f"Garage (00:00:5e:00:53:01, {HOST_2})",
    ]
    result = await _pick_and_link(hass, result["flow_id"], "1")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST_2


@pytest.mark.parametrize(
    "error",
    [
        Elke27ConnectionError("scan failed"),
        Elke27TimeoutError("scan timed out"),
        Elke27ProtocolError("Operation failed."),
    ],
    ids=["connection", "timeout", "protocol"],
)
async def test_discover_scan_error_opens_manual(
    hass: HomeAssistant,
    flow_client: Any,
    error: Elke27Error,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed first scan opens manual entry with no_panels_found, then links."""
    flow_client.async_discover.side_effect = error
    result = await _start_discover(hass)
    assert f"Elke27 discovery scan failed: {type(error).__name__}" in caplog.messages
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual"
    assert result["errors"] == {"base": "no_panels_found"}
    flow_client.async_link.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST
    assert CONF_PANEL not in result["data"]


async def test_discover_rescan_error_opens_manual(
    hass: HomeAssistant, flow_client: Any, create_client: MagicMock
) -> None:
    """A failed Rescan opens manual entry, forgets the scan, and uses a fresh client."""
    flow_client.async_discover.side_effect = [
        list(_panels()),
        Elke27ConnectionError("scan failed"),
    ]
    result = await _start_discover(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PANEL: CONF_RESCAN}
    )
    assert create_client.call_args_list == [call(), call()]
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual"
    assert result["errors"] == {"base": "no_panels_found"}
    flow_client.async_link.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: "192.0.2.77",
            CONF_ACCESS_CODE: ACCESS_CODE,
            CONF_PASSPHRASE: PASSPHRASE,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert flow_client.async_link.await_args.kwargs["host"] == "192.0.2.77"
    assert CONF_PANEL not in result["data"]


async def test_discover_invalid_argument_is_not_swallowed(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """Only Elke27Error falls back to manual; other discovery errors still raise."""
    flow_client.async_discover.side_effect = Elke27InvalidArgument("bad call")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with pytest.raises(Elke27InvalidArgument, match="bad call"):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_SETUP_METHOD: SETUP_METHOD_DISCOVER}
        )
    flow_client.async_link.assert_not_awaited()


async def test_discovery_entry_stores_discovered_panel_asdict(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """A discovered entry stores exactly the DiscoveredPanel fields, and its MAC."""
    panel = DiscoveredPanel(
        host=HOST,
        port=PORT,
        tls_port=2601,
        panel_name="Kitchen",
        panel_serial=PANEL_SERIAL,
        panel_mac="00:00:5e:00:53:00",
    )
    flow_client.async_discover.side_effect = [[panel]]
    result = await _start_discover(hass)
    assert result["step_id"] == "link"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PANEL] == {
        "host": HOST,
        "port": PORT,
        "tls_port": 2601,
        "panel_name": "Kitchen",
        "panel_serial": PANEL_SERIAL,
        "panel_mac": "00:00:5e:00:53:00",
    }
    assert result["data"][CONF_PANEL] == dataclasses.asdict(panel)
    assert result["data"][CONF_PANEL_MAC] == "00005E005300"


STORED_PANELS: list[dict[str, Any] | None] = [
    dataclasses.asdict(
        DiscoveredPanel(
            host=HOST, port=PORT, panel_name="Kitchen", panel_mac="00:00:5e:00:53:00"
        )
    ),
    {"host": HOST, "port": PORT, "mac": "00:00:5e:00:53:00"},
    {
        "panel_host": HOST,
        "panel_mac": "00:00:5e:00:53:00",
        "host": HOST,
        "mac": "00:00:5e:00:53:00",
        "name": "Kitchen",
        "serial": PANEL_SERIAL,
        "source_host": HOST,
    },
    {},
    None,
]


@pytest.mark.parametrize(
    "stored",
    STORED_PANELS,
    ids=["asdict", "0.1.x", "0.2.x normalized", "empty", "absent"],
)
async def test_reauth_keeps_stored_panel_unchanged(
    hass: HomeAssistant,
    flow_client: Any,
    mock_config_entry: MockConfigEntry,
    mock_discover_host: AsyncMock,
    stored: dict[str, Any] | None,
) -> None:
    """Reauth leaves the stored panel exactly as it was, in every stored shape."""
    data = dict(mock_config_entry.data)
    if stored is not None:
        data[CONF_PANEL] = dict(stored)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Test Panel", unique_id=PANEL_MAC, data=data
    )
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data.get(CONF_PANEL) == stored
    assert (CONF_PANEL in entry.data) is (stored is not None)
    mock_discover_host.assert_awaited_once()
    flow_client.async_discover.assert_not_awaited()


async def test_reauth_does_not_use_stored_panel_for_selection(
    hass: HomeAssistant, flow_client: Any, mock_config_entry: MockConfigEntry
) -> None:
    """Reauth links the entry's host, never the host in the stored panel."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Panel",
        unique_id=PANEL_MAC,
        data={
            **mock_config_entry.data,
            CONF_PANEL: {"host": "192.0.2.99", "port": 2601, "panel_name": "Other"},
        },
    )
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["reason"] == "reauth_successful"
    assert flow_client.async_link.await_args.kwargs["host"] == HOST
    assert flow_client.async_link.await_args.kwargs["port"] == PORT


@pytest.mark.parametrize(
    ("panel", "label"),
    [
        (
            DiscoveredPanel(
                host="192.0.2.20",
                port=PORT,
                panel_name="Kitchen",
                panel_serial=PANEL_SERIAL,
                panel_mac="00:00:5e:00:53:00",
            ),
            "Kitchen (00:00:5e:00:53:00, 192.0.2.20)",
        ),
        (
            DiscoveredPanel(host="192.0.2.20", port=PORT, panel_serial=PANEL_SERIAL),
            f"{PANEL_SERIAL} (192.0.2.20)",
        ),
        (DiscoveredPanel(host="192.0.2.20", port=PORT), "Panel (192.0.2.20)"),
    ],
    ids=["name and mac", "serial only", "host only"],
)
async def test_discovery_panel_label_typed(
    hass: HomeAssistant, flow_client: Any, panel: DiscoveredPanel, label: str
) -> None:
    """The label is the name (else serial, else Panel), then MAC and host; no model."""
    flow_client.async_discover.side_effect = [[panel, _panels()[1]]]
    result = await _start_discover(hass)
    options = _panel_select(result["data_schema"]).config["options"]
    assert options[1] == {"value": "0", "label": label}
    result = await _pick_and_link(hass, result["flow_id"], "0")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == "192.0.2.20"


@pytest.mark.parametrize(
    ("first", "second", "step"),
    [
        (
            DiscoveredPanel(host=HOST, port=PORT, panel_mac="00:00:5e:00:53:00"),
            DiscoveredPanel(host=HOST_2, port=PORT, panel_mac="00:00:5e:00:53:00"),
            "link",
        ),
        (
            DiscoveredPanel(host=HOST, port=PORT, panel_serial=PANEL_SERIAL),
            DiscoveredPanel(host=HOST_2, port=PORT, panel_serial=PANEL_SERIAL),
            "link",
        ),
        (
            DiscoveredPanel(host=HOST, port=PORT, panel_serial=PANEL_SERIAL),
            DiscoveredPanel(host=HOST, port=PORT, panel_serial=PANEL_SERIAL_2),
            "discover",
        ),
        (
            DiscoveredPanel(host=HOST, port=0),
            DiscoveredPanel(host=HOST, port=DEFAULT_PORT),
            "link",
        ),
        (
            DiscoveredPanel(host=HOST, port=PORT, panel_mac="00:00:5e:00:53:00"),
            DiscoveredPanel(host=HOST, port=PORT, panel_mac="00:00:5e:00:53:01"),
            "discover",
        ),
    ],
    ids=["same mac", "same serial", "other serial", "port 0", "same host"],
)
async def test_discovery_dedupes_by_mac_then_serial_then_address(
    hass: HomeAssistant,
    flow_client: Any,
    first: DiscoveredPanel,
    second: DiscoveredPanel,
    step: str,
) -> None:
    """Duplicate replies collapse by MAC, then serial, then host and port."""
    flow_client.async_discover.side_effect = [[first, second]]
    result = await _start_discover(hass)
    assert result["step_id"] == step
    result = await _pick_and_link(
        hass, result["flow_id"], "0" if step == "discover" else None
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST


async def test_discover_port_zero_links_default_port(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """A discovered port of 0 links and stores the default port."""
    flow_client.async_discover.side_effect = [
        [DiscoveredPanel(host=HOST, port=0, panel_mac="00:00:5e:00:53:00")]
    ]
    result = await _start_discover(hass)
    assert result["step_id"] == "link"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert flow_client.async_link.await_args.kwargs["port"] == DEFAULT_PORT
    assert result["data"][CONF_PORT] == DEFAULT_PORT


def _add_entry_at_port(hass: HomeAssistant, port: int) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: HOST, CONF_PORT: port},
        unique_id="existing",
    ).add_to_hass(hass)


@pytest.mark.parametrize(
    ("panel_port", "entry_port"),
    [(PORT, PORT), (0, DEFAULT_PORT)],
    ids=["same port", "port 0 is the default port"],
)
async def test_is_panel_configured_typed(
    hass: HomeAssistant, flow_client: Any, panel_port: int, entry_port: int
) -> None:
    """A panel with an entry at its host and port aborts before the link form."""
    _add_entry_at_port(hass, entry_port)
    flow_client.async_discover.side_effect = [
        [dataclasses.replace(_panels()[0], port=panel_port)]
    ]
    result = await _start_discover(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    flow_client.async_link.assert_not_awaited()


async def test_panel_at_other_port_is_not_configured(
    hass: HomeAssistant, flow_client: Any
) -> None:
    """An entry at the same host but another port doesn't block the panel."""
    _add_entry_at_port(hass, PORT + 1)
    flow_client.async_discover.side_effect = [[_panels()[0]]]
    result = await _start_discover(hass)
    assert result["step_id"] == "link"
    result = await _pick_and_link(hass, result["flow_id"], None)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST
    assert result["data"][CONF_PORT] == PORT


async def _link_failure_on(
    hass: HomeAssistant, flow_client: Any, step: str, entry: MockConfigEntry
) -> tuple[dict[str, Any], dict[str, str]]:
    user_input = {CONF_ACCESS_CODE: ACCESS_CODE, CONF_PASSPHRASE: PASSPHRASE}
    if step == "manual":
        result = await _start_manual(hass)
        user_input = {CONF_HOST: HOST, **user_input}
    elif step == "link":
        flow_client.async_discover.side_effect = [[_panels()[0]]]
        result = await _start_discover(hass)
    else:
        entry.add_to_hass(hass)
        result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    return result, user_input


@pytest.mark.parametrize(
    ("side_effect", "error"),
    [
        (Elke27LinkSlotsFullError(), "no_link_slots"),
        (Elke27LinkSlotsFullError(panel_error_code=11010), "no_link_slots"),
        (Elke27Error("full", code="link_slots_full", is_transient=False), "unknown"),
    ],
    ids=["slots full", "slots full with code", "base error with the code"],
)
@pytest.mark.parametrize(
    ("step", "outcome"),
    [
        ("manual", FlowResultType.CREATE_ENTRY),
        ("link", FlowResultType.CREATE_ENTRY),
        ("reauth_confirm", FlowResultType.ABORT),
    ],
    ids=["manual", "link", "reauth_confirm"],
)
async def test_link_slots_full_maps_by_type(
    hass: HomeAssistant,
    flow_client: Any,
    mock_config_entry: MockConfigEntry,
    step: str,
    outcome: FlowResultType,
    side_effect: Elke27Error,
    error: str,
) -> None:
    """no_link_slots comes from the error type, and a retry then succeeds."""
    flow_client.async_link.side_effect = side_effect
    result, user_input = await _link_failure_on(
        hass, flow_client, step, mock_config_entry
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    assert result["errors"] == {"base": error}
    flow_client.async_link.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is outcome
    if outcome is FlowResultType.ABORT:
        assert result["reason"] == "reauth_successful"
