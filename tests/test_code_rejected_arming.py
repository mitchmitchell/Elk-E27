# ruff: noqa: S101 -- asserts are the contract under test
"""
A code the panel rejects (any code-rejected panel error), through HA.

The refusal reaches the caller as ServiceValidationError(code_rejected),
never re-wrapped as a zone-bypass or automatic-arming failure. Zones this
call bypassed are rolled back first; a failed rollback is logged by zone
number only and never replaces the refusal.
"""

from __future__ import annotations

import dataclasses
import logging
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from elke27_lib import AreaState, PanelSnapshot, ZoneState
from elke27_lib.errors import Elke27PanelError
from elke27_lib.events import (
    UNSET_AT,
    UNSET_CLASSIFICATION,
    UNSET_ROUTE,
    UNSET_SEQ,
    UNSET_SESSION_ID,
    ZoneStatusUpdated,
)
import pytest

from custom_components.elke27.const import DOMAIN, ISSUE_ZONES_STILL_BYPASSED
from custom_components.elke27.zone_notifications import zones_still_bypassed_issue_id
from homeassistant.const import ATTR_CODE
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from tests.conftest import (
    ClientHarness,
    FakeClient,
    Setup,
    command_result,
    snapshot_with,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant

ALARM = "alarm_control_panel.house"
CODE = "1234"


# Literal panel codes, not read from the set under test.
REJECTED_CODES = [11004, 11008, 11037]


@pytest.fixture(autouse=True, params=REJECTED_CODES, ids=lambda c: f"panel_{c}")
def rejected_code(request: pytest.FixtureRequest) -> int:
    """Run every test once per code-rejected panel error code."""
    return request.param


class ScriptedClient(FakeClient):
    """Write outcomes popped in order; ``None`` means accepted."""

    def __init__(
        self, outcomes: list[BaseException | object | None], rejected_code: int
    ) -> None:
        """Script each write's outcome; REJECT raises ``rejected_code``."""
        super().__init__(command_result(refresh=True))
        self.rejected_code = rejected_code
        self.outcomes = list(outcomes)
        self.on_arm_refused: Callable[[], None] | None = None
        self.snapshot = snapshot_with(
            self.snapshot,
            areas={1: AreaState(area_id=1, name="House", ready=False)},
            zones={
                1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=True),
                2: ZoneState(zone_id=2, name="Back Door", area_id=1, open=True),
            },
        )

    async def _write(self, kind: str, **params: Any) -> Any:
        self.calls.append((kind, params))
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is REJECT:
            if kind == "arm" and self.on_arm_refused is not None:
                self.on_arm_refused()
            raise Elke27PanelError(self.rejected_code, "not authorized")
        if outcome is not None:
            raise outcome
        return self.write_result

    def writes(self) -> list[tuple[str, int | None, bool | None]]:
        """Bypass and arm writes as (kind, zone, bypassed)."""
        return [
            (kind, params.get("zone_id"), params.get("bypassed"))
            for kind, params in self.calls
            if kind in {"bypass", "arm"}
        ]


# Scripted refusal: ScriptedClient raises its rejected_code panel error.
REJECT = object()


def _assert_code_rejected(err: pytest.ExceptionInfo[ServiceValidationError]) -> None:
    assert type(err.value) is ServiceValidationError
    assert err.value.translation_key == "code_rejected"
    assert CODE not in str(err.value)


async def test_custom_bypass_rejected_code_rolls_back_and_raises_code_rejected(
    rejected_code: int, hass: HomeAssistant, setup: Setup
) -> None:
    """A refused second bypass rolls back the first and raises code_rejected."""
    # Zone 1 bypass accepted, zone 2 bypass refused, the rollback of zone 1 ok.
    client = ScriptedClient([None, REJECT, None], rejected_code)
    await setup(client)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_custom_bypass",
            {"entity_id": ALARM, ATTR_CODE: CODE},
            blocking=True,
        )
    _assert_code_rejected(err)
    assert client.writes() == [
        ("bypass", 1, True),
        ("bypass", 2, True),
        ("bypass", 1, False),
    ]


async def test_custom_bypass_arm_rejected_rolls_back_bypasses(
    rejected_code: int, hass: HomeAssistant, setup: Setup
) -> None:
    """A refused arm rolls back both bypasses and raises code_rejected."""
    client = ScriptedClient([None, None, REJECT], rejected_code)
    await setup(client)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_custom_bypass",
            {"entity_id": ALARM, ATTR_CODE: CODE},
            blocking=True,
        )
    _assert_code_rejected(err)
    assert client.writes() == [
        ("bypass", 1, True),
        ("bypass", 2, True),
        ("arm", None, None),
        ("bypass", 2, False),
        ("bypass", 1, False),
    ]


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        # The first bypass is refused: nothing to roll back.
        ([REJECT], [("bypass", 1, True)]),
        # Both bypasses accepted, the arm refused: both rolled back.
        (
            [None, None, REJECT],
            [
                ("bypass", 1, True),
                ("bypass", 2, True),
                ("arm", None, None),
                ("bypass", 2, False),
                ("bypass", 1, False),
            ],
        ),
    ],
    ids=["bypass_refused", "arm_refused"],
)
async def test_arm_automatic_rejected_code_raises_code_rejected(
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    outcomes: list[BaseException | None],
    expected: list[tuple[str, int | None, bool | None]],
) -> None:
    """alarm_arm_automatic raises code_rejected and rolls back what it bypassed."""
    client = ScriptedClient(outcomes, rejected_code)
    await setup(client)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {"entity_id": ALARM, "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    _assert_code_rejected(err)
    assert client.writes() == expected


@pytest.mark.parametrize("service", ["custom_bypass", "arm_automatic"])
async def test_rollback_failure_still_raises_code_rejected(
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    caplog: pytest.LogCaptureFixture,
    service: str,
) -> None:
    """A failed rollback still raises code_rejected and logs zone numbers only."""
    # Both bypasses accepted, the arm refused, then the un-bypass of zone 2
    # fails (the panel refuses the same code) while zone 1 is undone.
    client = ScriptedClient([None, None, REJECT, REJECT, None], rejected_code)
    await setup(client)
    caplog.set_level(logging.WARNING, logger="custom_components.elke27")
    if service == "custom_bypass":
        call = ("alarm_control_panel", "alarm_arm_custom_bypass", {})
    else:
        call = ("elke27", "alarm_arm_automatic", {"mode": "away"})
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            call[0],
            call[1],
            {"entity_id": ALARM, ATTR_CODE: CODE, **call[2]},
            blocking=True,
        )
    _assert_code_rejected(err)
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        m == "Code rejected; zones still bypassed after rollback: 2" for m in messages
    )
    for message in messages:
        assert CODE not in message
        assert "Back Door" not in message


def _unbypassed(snapshot: PanelSnapshot, zone_ids: list[int]) -> PanelSnapshot:
    zones = {
        zone_id: (
            dataclasses.replace(zone, bypassed=False) if zone_id in zone_ids else zone
        )
        for zone_id, zone in snapshot.zones.items()
    }
    return dataclasses.replace(snapshot, zones=MappingProxyType(zones))


def _zone_report(zone_id: int) -> ZoneStatusUpdated:
    return ZoneStatusUpdated(
        kind=ZoneStatusUpdated.KIND,
        at=UNSET_AT,
        seq=UNSET_SEQ,
        classification=UNSET_CLASSIFICATION,
        route=UNSET_ROUTE,
        session_id=UNSET_SESSION_ID,
        zone_id=zone_id,
        changed_fields=(),
        status_confirmed=True,
    )


def _arm_automatic_issues(hass: HomeAssistant) -> list[ir.Issue]:
    return [
        issue
        for (_domain, issue_id), issue in ir.async_get(hass).issues.items()
        if issue_id.startswith("elke27_arm_automatic_")
    ]


def _arm_automatic_reports(
    hass: HomeAssistant,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    hass.bus.async_listen(
        "elke27_arm_automatic_failed", lambda event: events.append(dict(event.data))
    )
    return events, []


@pytest.mark.parametrize(
    ("outcomes", "stage", "zone_id", "bypassed", "rolled_back", "still", "issue_count"),
    [
        ([REJECT], "bypass", 1, [], [], [], 0),
        ([None, REJECT, None], "bypass", 2, [1], [1], [], 0),
        ([None, None, REJECT, REJECT, None], "arm", None, [1, 2], [1], [2], 1),
    ],
    ids=["nothing_bypassed", "bypass_stage_rolled_back", "arm_stage_failed_rollback"],
)
async def test_arm_automatic_rejected_code_fires_event_and_issues_only_leftovers(
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    caplog: pytest.LogCaptureFixture,
    outcomes: list[BaseException | None],
    stage: str,
    zone_id: int | None,
    bypassed: list[int],
    rolled_back: list[int],
    still: list[int],
    issue_count: int,
) -> None:
    """alarm_arm_automatic reports the refusal; an issue appears only for leftovers."""
    client = ScriptedClient(outcomes, rejected_code)
    await setup(client)

    def report_before_failure() -> None:
        client.snapshot = _unbypassed(client.snapshot, still)
        for still_id in still:
            mock_client.emit(_zone_report(still_id))

    client.on_arm_refused = report_before_failure
    caplog.set_level(logging.DEBUG, logger="custom_components.elke27")
    events, _ = _arm_automatic_reports(hass)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {"entity_id": ALARM, "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    _assert_code_rejected(err)
    await hass.async_block_till_done()
    assert len(events) == 1
    data = events[0]
    assert data["stage"] == stage
    assert data["outcome"] == "not_armed"
    assert data["zone_id"] == zone_id
    assert data["bypassed_zone_ids"] == bypassed
    assert data["rolled_back_zone_ids"] == rolled_back
    assert data["still_bypassed_zone_ids"] == still
    assert CODE not in str(data)
    issues = _arm_automatic_issues(hass)
    assert len(issues) == issue_count
    for issue in issues:
        assert CODE not in str(issue.translation_placeholders)
        assert CODE not in (issue.translation_key or "")
    if issue_count:
        for still_id in still:
            mock_client.emit(_zone_report(still_id))
        await hass.async_block_till_done()
        assert _arm_automatic_issues(hass) == []
    for record in caplog.records:
        assert CODE not in record.getMessage()


async def test_custom_bypass_failed_rollback_notifies_still_bypassed_zones(
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A failed custom-bypass rollback raises an issue for the still-bypassed zone."""
    client = ScriptedClient([None, None, REJECT, REJECT, None], rejected_code)
    await setup(client)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_custom_bypass",
            {"entity_id": ALARM, ATTR_CODE: CODE},
            blocking=True,
        )
    _assert_code_rejected(err)
    await hass.async_block_till_done()
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    issue = issue_registry.async_get_issue(
        DOMAIN, zones_still_bypassed_issue_id(entry_id)
    )
    assert issue is not None
    assert issue.translation_key == f"{ISSUE_ZONES_STILL_BYPASSED}_one"
    assert issue.is_fixable is False
    assert "2" in ((issue.translation_placeholders or {}).get("zones") or "")
    assert CODE not in str(issue.translation_placeholders)


async def test_custom_bypass_full_rollback_creates_no_notification(
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A custom-bypass refusal whose rollback succeeds raises no issue."""
    client = ScriptedClient([None, None, REJECT], rejected_code)
    await setup(client)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_custom_bypass",
            {"entity_id": ALARM, ATTR_CODE: CODE},
            blocking=True,
        )
    await hass.async_block_till_done()
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    assert (
        issue_registry.async_get_issue(DOMAIN, zones_still_bypassed_issue_id(entry_id))
        is None
    )


def _assert_no_error_logs(caplog: pytest.LogCaptureFixture) -> None:
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize(
    ("domain", "service", "target", "extra"),
    [
        ("alarm_control_panel", "alarm_disarm", ALARM, {}),
        ("alarm_control_panel", "alarm_arm_away", ALARM, {}),
        ("alarm_control_panel", "alarm_arm_custom_bypass", ALARM, {}),
        ("elke27", "alarm_arm_automatic", ALARM, {"mode": "away"}),
        ("elke27", "zone_bypass", "binary_sensor.house_front_door", {"bypass": True}),
    ],
    ids=["disarm", "arm", "custom_bypass", "arm_automatic", "zone_bypass"],
)
async def test_every_code_path_raises_code_rejected_without_error_log(
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    caplog: pytest.LogCaptureFixture,
    domain: str,
    service: str,
    target: str,
    extra: dict[str, Any],
) -> None:
    """Every code path raises code_rejected without logging an error."""
    client = ScriptedClient([REJECT, None, None], rejected_code)
    await setup(client)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            domain,
            service,
            {"entity_id": target, ATTR_CODE: CODE, **extra},
            blocking=True,
        )
    _assert_code_rejected(err)
    await hass.async_block_till_done()
    _assert_no_error_logs(caplog)


async def test_custom_bypass_rollback_raises_code_rejected_without_error_log(
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A custom-bypass refusal with a failed rollback logs no error."""
    client = ScriptedClient([None, None, REJECT, REJECT, None], rejected_code)
    await setup(client)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_custom_bypass",
            {"entity_id": ALARM, ATTR_CODE: CODE},
            blocking=True,
        )
    _assert_code_rejected(err)
    await hass.async_block_till_done()
    _assert_no_error_logs(caplog)
