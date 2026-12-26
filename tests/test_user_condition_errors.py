# ruff: noqa: S101 -- asserts are the contract under test
"""
A user-condition panel refusal (not ready, in alarm, ...), through HA.

Each refusal reaches the caller as a translated ServiceValidationError with
its own key, handled exactly like a rejected code: never re-wrapped, zones
this call bypassed are rolled back first, the automatic-arming event and
notification still fire, and nothing is logged at ERROR level.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from elke27_lib import AreaState, ZoneState
from elke27_lib.client import Result
from elke27_lib.errors import Elke27AuthError, Elke27PanelError
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.elke27 import coordinator as hub_module
from custom_components.elke27.const import DOMAIN
from custom_components.elke27.errors import code_rejected_error, command_error
from custom_components.elke27.zone_notifications import zones_still_bypassed_issue_id
from homeassistant.const import ATTR_CODE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from tests.conftest import (
    FakeClient,
    Setup,
    command_result,
    entity_ids,
    panel_snapshot,
    reauth_flows,
    snapshot_with,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

ALARM = "alarm_control_panel.house"
CODE = "1234"


def _two_area_panel_snapshot() -> Any:
    """Open zones in both areas so automatic arming bypasses before arm."""
    return dataclasses.replace(
        panel_snapshot(),
        areas=MappingProxyType(
            {
                1: AreaState(area_id=1, name="House", ready=False),
                2: AreaState(area_id=2, name="Garage", ready=True),
            }
        ),
        zones=MappingProxyType(
            {
                1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=True),
                2: ZoneState(zone_id=2, name="Back Door", area_id=1, open=True),
                4: ZoneState(zone_id=4, name="Garage Door", area_id=2, open=True),
            }
        ),
    )


# 11028 (not allowed while armed) is a user error too, but it keeps the
# "already armed" handling: no rollback. It is tested on its own below.
# Literal panel codes and keys, not read from the mapping under test.
USER_CONDITION_CODES = [
    (11015, "not_ready"),
    (11023, "not_bypassable"),
    (11027, "in_alarm"),
    (11038, "code_rejected"),
]


@pytest.fixture(params=USER_CONDITION_CODES, ids=lambda c: f"panel_{c[0]}")
def code_and_key(request: pytest.FixtureRequest) -> tuple[int, str]:
    """Run parametrized tests once per user-condition panel error code."""
    return request.param


@pytest.fixture
def rejected_code(code_and_key: tuple[int, str]) -> int:
    """Return the panel error code under test."""
    return code_and_key[0]


class ScriptedClient(FakeClient):
    """Write outcomes popped in order; ``None`` means accepted."""

    def __init__(
        self, outcomes: list[BaseException | object | None], rejected_code: int
    ) -> None:
        """Script each write's outcome; REJECT raises ``rejected_code``."""
        super().__init__(command_result(refresh=True))
        self.rejected_code = rejected_code
        self.outcomes = list(outcomes)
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


class ArmedAfterRefusalClient(ScriptedClient):
    """Reports the area disarmed until an arm write was attempted, then armed."""

    async def _execute(self, command_key: str, **params: Any) -> Any:
        result = await super()._execute(command_key, **params)
        if command_key == "area_get_status" and any(
            kind == "arm" for kind, _ in self.calls
        ):
            return Result.success({"arm_state": "ARMED_AWAY"})
        return result


class TwoAreaArmRefusalClient(FakeClient):
    """Two-area snapshot; refuse ``arm`` per area with the given panel codes."""

    def __init__(self, snapshot: Any, arm_refusals: dict[int, int]) -> None:
        """Install the snapshot and map each area id to its arm refusal code."""
        super().__init__(command_result(refresh=True))
        self.snapshot = snapshot
        self.arm_refusals = arm_refusals

    async def _write(self, kind: str, **params: Any) -> Any:
        self.calls.append((kind, params))
        if kind == "arm":
            area_id = params.get("area_id")
            if area_id in self.arm_refusals:
                raise Elke27PanelError(self.arm_refusals[area_id], "refused")
        if isinstance(self.write_result, BaseException):
            raise self.write_result
        return self.write_result


def _assert_code_rejected(
    err: pytest.ExceptionInfo[ServiceValidationError], key: str
) -> None:
    assert type(err.value) is ServiceValidationError
    assert err.value.translation_key == key
    assert CODE not in str(err.value)


async def test_custom_bypass_rejected_code_rolls_back_and_raises_code_rejected(
    code_and_key: tuple[int, str],
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
) -> None:
    """A refused bypass rolls back the earlier bypass and raises the code's key."""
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
    _assert_code_rejected(err, code_and_key[1])
    assert client.writes() == [
        ("bypass", 1, True),
        ("bypass", 2, True),
        ("bypass", 1, False),
    ]


async def test_custom_bypass_arm_rejected_rolls_back_bypasses(
    code_and_key: tuple[int, str],
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
) -> None:
    """A refused arm after custom bypass rolls back the bypasses."""
    client = ScriptedClient([None, None, REJECT], rejected_code)
    await setup(client)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_custom_bypass",
            {"entity_id": ALARM, ATTR_CODE: CODE},
            blocking=True,
        )
    _assert_code_rejected(err, code_and_key[1])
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
    code_and_key: tuple[int, str],
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    outcomes: list[BaseException | None],
    expected: list[tuple[str, int | None, bool | None]],
) -> None:
    """Automatic arming refused with a user-condition code raises that code's key."""
    client = ScriptedClient(outcomes, rejected_code)
    await setup(client)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {"entity_id": ALARM, "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    _assert_code_rejected(err, code_and_key[1])
    assert client.writes() == expected


@pytest.mark.parametrize("service", ["custom_bypass", "arm_automatic"])
async def test_rollback_failure_still_raises_code_rejected(
    code_and_key: tuple[int, str],
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    caplog: pytest.LogCaptureFixture,
    service: str,
) -> None:
    """A failed rollback still raises the original refusal's key."""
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
    _assert_code_rejected(err, code_and_key[1])
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        m == "Code rejected; zones still bypassed after rollback: 2" for m in messages
    )
    for message in messages:
        assert CODE not in message
        assert "Back Door" not in message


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
    code_and_key: tuple[int, str],
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    caplog: pytest.LogCaptureFixture,
    outcomes: list[BaseException | None],
    stage: str,
    zone_id: int | None,
    bypassed: list[int],
    rolled_back: list[int],
    still: list[int],
    issue_count: int,
) -> None:
    """A refused automatic arm fires the event and reports only zones left bypassed."""
    client = ScriptedClient(outcomes, rejected_code)
    await setup(client)
    caplog.set_level(logging.DEBUG, logger="custom_components.elke27")
    events, _ = _arm_automatic_reports(hass)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {"entity_id": ALARM, "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    _assert_code_rejected(err, code_and_key[1])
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
    issues = [
        issue
        for (_domain, issue_id), issue in ir.async_get(hass).issues.items()
        if issue_id.startswith("elke27_arm_automatic_")
    ]
    assert len(issues) == issue_count
    for issue in issues:
        assert CODE not in str(issue.translation_placeholders)
        assert CODE not in (issue.translation_key or "")
    for record in caplog.records:
        assert CODE not in record.getMessage()


async def test_custom_bypass_failed_rollback_notifies_still_bypassed_zones(
    code_and_key: tuple[int, str],
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A failed custom-bypass rollback notifies the zones still bypassed."""
    client = ScriptedClient([None, None, REJECT, REJECT, None], rejected_code)
    await setup(client)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_custom_bypass",
            {"entity_id": ALARM, ATTR_CODE: CODE},
            blocking=True,
        )
    _assert_code_rejected(err, code_and_key[1])
    await hass.async_block_till_done()
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    issue = issue_registry.async_get_issue(
        DOMAIN, zones_still_bypassed_issue_id(entry_id)
    )
    assert issue is not None
    assert "2" in ((issue.translation_placeholders or {}).get("zones") or "")
    assert CODE not in str(issue.translation_placeholders)


async def test_custom_bypass_full_rollback_creates_no_notification(
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A complete custom-bypass rollback creates no notification."""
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
    code_and_key: tuple[int, str],
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    caplog: pytest.LogCaptureFixture,
    domain: str,
    service: str,
    target: str,
    extra: dict[str, Any],
) -> None:
    """Every service path raises the refusal key without logging an error."""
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
    _assert_code_rejected(err, code_and_key[1])
    await hass.async_block_till_done()
    _assert_no_error_logs(caplog)


async def test_custom_bypass_rollback_raises_code_rejected_without_error_log(
    code_and_key: tuple[int, str],
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Custom-bypass rollback raises the refusal key without logging an error."""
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
    _assert_code_rejected(err, code_and_key[1])
    await hass.async_block_till_done()
    _assert_no_error_logs(caplog)


def test_command_error_maps_each_code_to_its_key(
    code_and_key: tuple[int, str], caplog: pytest.LogCaptureFixture
) -> None:
    """command_error maps each user-condition code to its own key."""
    code, key = code_and_key
    caplog.set_level(logging.DEBUG)
    panel_err = Elke27PanelError(code, "refused")
    result = command_error(panel_err)
    assert type(result) is ServiceValidationError
    assert result.translation_domain == "elke27"
    assert result.translation_key == key
    assert code_rejected_error(panel_err) is not None
    assert code_rejected_error(result) is result
    _assert_no_error_logs(caplog)


def test_every_key_has_an_english_message(code_and_key: tuple[int, str]) -> None:
    """Every user-condition key has an English message."""
    root = Path(__file__).parent.parent / "custom_components" / "elke27"
    for name in ("strings.json", "translations/en.json"):
        data = json.loads((root / name).read_text())
        assert data["exceptions"][code_and_key[1]]["message"]


def test_unmapped_code_stays_home_assistant_error() -> None:
    """An unmapped panel code stays a plain HomeAssistantError."""
    result = command_error(Elke27PanelError(11033, "other"))
    assert type(result) is HomeAssistantError


def test_not_allowed_armed_is_user_error_without_rollback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """11028 is a user error that keeps the already-armed handling without rollback."""
    caplog.set_level(logging.DEBUG)
    panel_err = Elke27PanelError(11028, "refused")
    result = command_error(panel_err)
    assert type(result) is ServiceValidationError
    assert result.translation_key == "not_allowed_armed"
    # Not a rollback refusal: an armed area may rely on its bypasses.
    assert code_rejected_error(panel_err) is None
    assert code_rejected_error(result) is None
    _assert_no_error_logs(caplog)


async def test_multi_area_mixed_user_refusals_combined_message(
    hass: HomeAssistant, setup: Setup
) -> None:
    """Different user refusals in two areas produce readable English in one error."""
    client = TwoAreaArmRefusalClient(
        _two_area_panel_snapshot(),
        arm_refusals={1: 11015, 2: 11027},
    )
    await setup(client)
    panels = sorted(entity_ids(hass, "alarm_control_panel"))
    assert len(panels) == len(_two_area_panel_snapshot().areas)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {"entity_id": panels, "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    assert err.value.translation_key == "arm_automatic_multi_failed"
    ph = err.value.translation_placeholders or {}
    assert ph.get("failed_count") == "2"
    assert ph.get("total_count") == "2"
    names = ph.get("failed_area_names", "")
    assert sorted(names.split(", ")) == ["Garage", "House"]
    assert CODE not in str(err.value)


async def test_multi_area_rejected_code_and_not_ready_combined_message(
    hass: HomeAssistant, setup: Setup
) -> None:
    """A rejected code in one area and not ready in another stay readable."""
    client = TwoAreaArmRefusalClient(
        _two_area_panel_snapshot(),
        arm_refusals={1: 11008, 2: 11015},
    )
    await setup(client)
    panels = sorted(entity_ids(hass, "alarm_control_panel"))
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {"entity_id": panels, "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    assert err.value.translation_key == "arm_automatic_multi_failed"
    ph = err.value.translation_placeholders or {}
    assert ph.get("failed_count") == "2"
    assert ph.get("total_count") == "2"
    names = ph.get("failed_area_names", "")
    assert sorted(names.split(", ")) == ["Garage", "House"]
    assert CODE not in str(err.value)


async def test_arm_away_not_allowed_armed_without_error_log(
    hass: HomeAssistant, setup: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    """Arm away refused with 11028 does not log an error."""
    client = ScriptedClient([REJECT], 11028)
    await setup(client)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_away",
            {"entity_id": ALARM, ATTR_CODE: CODE},
            blocking=True,
        )
    assert err.value.translation_key == "not_allowed_armed"
    await hass.async_block_till_done()
    _assert_no_error_logs(caplog)


async def test_arm_automatic_client_11028_keeps_bypasses(
    hass: HomeAssistant, setup: Setup
) -> None:
    """A client 11028 on arm keeps the bypasses and reports an uncertain arm."""
    client = ScriptedClient([None, None, REJECT], 11028)
    await setup(client)
    with (
        patch.object(hub_module, "ARM_STATUS_POLL_INTERVAL", 0.01),
        patch.object(hub_module, "ARM_STATUS_POLL_TIMEOUT", 0.05),
        pytest.raises(HomeAssistantError) as err,
    ):
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {"entity_id": ALARM, "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    assert (
        err.value.translation_key == "arm_automatic_uncertain_with_bypasses_named_other"
    )
    assert client.writes() == [
        ("bypass", 1, True),
        ("bypass", 2, True),
        ("arm", None, None),
    ]


async def test_arm_automatic_client_11028_area_armed_after_refusal_is_no_op(
    hass: HomeAssistant, setup: Setup
) -> None:
    """A client 11028 on arm with the area armed ends quietly, bypasses kept."""
    client = ArmedAfterRefusalClient([None, None, REJECT], 11028)
    await setup(client)
    failures = async_capture_events(hass, "elke27_arm_automatic_failed")
    with (
        patch.object(hub_module, "ARM_STATUS_POLL_INTERVAL", 0.01),
        patch.object(hub_module, "ARM_STATUS_POLL_TIMEOUT", 0.05),
    ):
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {"entity_id": ALARM, "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    await hass.async_block_till_done()
    assert client.writes() == [
        ("bypass", 1, True),
        ("bypass", 2, True),
        ("arm", None, None),
    ]
    assert failures == []


async def test_arm_automatic_bypass_auth_error_starts_reauth(
    hass: HomeAssistant, setup: Setup
) -> None:
    """An auth error on the first bypass starts reauth and sends nothing else."""
    client = ScriptedClient([Elke27AuthError("bad")], 11008)
    await setup(client)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {"entity_id": ALARM, "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    assert err.value.translation_key == "arm_automatic_not_armed_zone_named"
    await hass.async_block_till_done()
    assert len(reauth_flows(hass)) == 1
    assert client.writes() == [("bypass", 1, True)]
