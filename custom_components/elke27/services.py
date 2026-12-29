"""Elke27 service schemas and handlers."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from typing import TYPE_CHECKING, Literal, NoReturn, cast

from elke27_lib import ArmMode, PanelSnapshot, ZoneState
from elke27_lib.errors import Elke27PinRequiredError
import probatio

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.target import (
    TargetSelection,
    async_extract_referenced_entity_ids,
)

from .arm_automatic_errors import (
    ARM_NOT_SENT_REASON,
    arm_automatic_cancelled_error,
    arm_automatic_multi_failed_error,
    arm_automatic_not_armed_error,
    arm_automatic_uncertain_error,
    async_arm_automatic_multi_failed_area_label,
    zone_bypass_failed_pin_required,
    zone_bypass_service_failed_error,
    zone_bypass_unacknowledged_failed_error,
    zone_bypass_unconfirmed_error,
)
from .arming import (
    PIN_REQUIRED_REASON,
    ZoneBypassFailedError,
    area_automatic_phrase,
    is_already_armed_refusal,
    is_definitive_refusal,
    validated_pin,
    zone_bypass_label,
    zone_display_label,
)
from .bypass_undo import (
    ZoneBypassOutcome,
    ZoneBypassTarget,
    async_complete_despite_cancel,
    async_undo_zone_bypass,
)
from .const import DOMAIN
from .entity import build_unique_id, unique_base
from .errors import (
    ZONE_BYPASS_PIN_ACTION,
    arm_mode_not_supported_validation,
    code_rejected_error,
    homeassistant_error,
    is_outcome_unknown_failure,
    pin_required_error,
    service_validation_error,
)
from .zone_notifications import (
    async_clear_zones_from_still_changed_issues,
    notify_arm_automatic_failure,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse
    from homeassistant.util.json import JsonObjectType, JsonValueType

    from .coordinator import Elke27DataUpdateCoordinator
    from .models import Elke27ConfigEntry, Elke27RuntimeData

_LOGGER = logging.getLogger(__package__)

SERVICE_ALARM_ARM_AUTOMATIC = "alarm_arm_automatic"


EVENT_ARM_AUTOMATIC_FAILED = "elke27_arm_automatic_failed"


ATTR_MODE = "mode"


ATTR_CODE = "code"


ATTR_AREA_ID = "area_id"


ATTR_ZONE_ID = "zone_id"


ATTR_REASON = "reason"


ATTR_STAGE = "stage"


ATTR_BYPASSED_ZONE_IDS = "bypassed_zone_ids"


ATTR_ROLLED_BACK_ZONE_IDS = "rolled_back_zone_ids"


ATTR_STILL_BYPASSED_ZONE_IDS = "still_bypassed_zone_ids"


ATTR_OUTCOME = "outcome"


STAGE_ARM_UNCERTAIN = "arm_uncertain"


STAGE_CANCELLED = "cancelled"


OUTCOME_NOT_ARMED = "not_armed"


OUTCOME_UNKNOWN = "unknown"


type _ArmAutomaticResult = Literal["armed", "already_armed"]


RESULT_ARMED: _ArmAutomaticResult = "armed"


RESULT_ALREADY_ARMED: _ArmAutomaticResult = "already_armed"


@dataclasses.dataclass(frozen=True, slots=True)
class _ArmAutomaticAreaOutcome:
    """What automatic arming did for one area that ended armed."""

    area_id: int
    result: _ArmAutomaticResult
    bypassed_zones: tuple[ZoneState, ...]
    area_name: str | None = None
    zone_base: str = ""


def _numeric_service_code(value: str) -> str:
    """Validate a service user code is numeric and not all zeros."""
    code = cv.string(value).strip()
    if not (code.isascii() and code.isdigit()):
        msg = "Code must be numeric"
        raise probatio.Invalid(msg)
    if not code.strip("0"):
        msg = "Code must not be all zeros"
        raise probatio.Invalid(msg)
    return code


SERVICE_ALARM_ARM_AUTOMATIC_SCHEMA = cv.make_entity_service_schema(
    {
        probatio.Required(ATTR_MODE): probatio.In(("away", "home")),
        probatio.Required(ATTR_CODE): _numeric_service_code,
    }
)


SERVICE_ZONE_BYPASS = "zone_bypass"


ATTR_BYPASS = "bypass"


SERVICE_ZONE_BYPASS_SCHEMA = cv.make_entity_service_schema(
    {
        probatio.Required(ATTR_CODE): _numeric_service_code,
        probatio.Optional(ATTR_BYPASS, default=True): cv.boolean,
    }
)


async def _async_handle_alarm_arm_automatic(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    """Handle the Elke27 automation arming service."""
    mode_name = call.data[ATTR_MODE]
    code = call.data[ATTR_CODE]

    entity_ids = _entity_ids_from_service_call(hass, call, Platform.ALARM_CONTROL_PANEL)
    if not entity_ids:
        raise service_validation_error(translation_key="no_alarm_panel_target")

    _validate_alarm_panel_targets(hass, entity_ids)

    # Each area is handled on its own: a failure in one area is reported and
    # does not stop the others, and areas armed earlier stay armed. Refusals
    # are never retried; within a failed area, its own bypasses are undone.
    failures: list[HomeAssistantError] = []
    failed_entity_ids: list[str] = []
    outcomes: list[tuple[str, _ArmAutomaticAreaOutcome]] = []
    for entity_id in entity_ids:
        try:
            outcome = await _async_arm_automatic_entity(
                hass,
                entity_id,
                mode_name,
                code,
            )
            outcomes.append((entity_id, outcome))
        except HomeAssistantError as err:
            failures.append(err)
            failed_entity_ids.append(entity_id)
    if len(failures) == 1 or _same_user_refusal(failures):
        raise failures[0]
    if failures:
        failed_area_names = [
            await _arm_automatic_failed_area_name(hass, failed_id)
            for failed_id in failed_entity_ids
        ]
        raise arm_automatic_multi_failed_error(
            failed_area_names,
            len(failures),
            len(entity_ids),
        ) from failures[0]
    if not call.return_response:
        return None
    try:
        return _arm_automatic_response(hass, mode_name, outcomes)
    except Exception:
        _LOGGER.exception(
            "Automatic arming succeeded, but its response data could not be built"
        )
        return _fallback_arm_automatic_response(mode_name, outcomes)


def _fallback_arm_automatic_response(
    mode_name: str,
    outcomes: Sequence[tuple[str, _ArmAutomaticAreaOutcome]],
) -> JsonObjectType:
    """Report the bypassed zones from the outcomes after a response build error."""
    zones = [
        zone for _entity_id, outcome in outcomes for zone in outcome.bypassed_zones
    ]
    labels: list[JsonValueType] = []
    with contextlib.suppress(Exception):
        labels.extend(zone_bypass_label(zone) for zone in zones)
    return {
        "mode": mode_name,
        "any_bypassed": bool(zones),
        "bypassed_zone_labels": labels,
        "bypassed_zones": [],
        "areas": [],
    }


def _arm_automatic_area_name(
    coordinator: Elke27DataUpdateCoordinator,
    entity_entry: er.RegistryEntry,
    area_id: int,
) -> str | None:
    """Return the panel area name, falling back to the entity name."""
    snapshot = coordinator.get_snapshot()
    area = snapshot.areas.get(area_id) if snapshot is not None else None
    if area is not None and (area.name or "").strip():
        return (area.name or "").strip()
    name = (entity_entry.name or entity_entry.original_name or "").strip()
    return name or None


def _arm_automatic_zone_response(
    hass: HomeAssistant,
    zone: ZoneState,
    *,
    area_id: int,
    area_entity_id: str,
    base: str,
    label: str,
) -> JsonObjectType:
    """Describe one zone that this call bypassed."""
    entity_id = er.async_get(hass).async_get_entity_id(
        Platform.BINARY_SENSOR, DOMAIN, build_unique_id(base, zone.zone_id)
    )
    name = (zone.name or "").strip() or None
    return {
        "zone_id": zone.zone_id,
        "name": name,
        "label": label,
        "entity_id": entity_id,
        "area_id": area_id,
        "area_entity_id": area_entity_id,
    }


def _arm_automatic_response(
    hass: HomeAssistant,
    mode_name: str,
    outcomes: Sequence[tuple[str, _ArmAutomaticAreaOutcome]],
) -> JsonObjectType:
    """Build the optional response of a successful automatic arming call."""
    areas: list[JsonValueType] = []
    all_zones: list[JsonValueType] = []
    labels: list[JsonValueType] = []
    for entity_id, outcome in outcomes:
        area_id = outcome.area_id
        area_labels = [zone_bypass_label(zone) for zone in outcome.bypassed_zones]
        zones: list[JsonValueType] = [
            _arm_automatic_zone_response(
                hass,
                zone,
                area_id=area_id,
                area_entity_id=entity_id,
                base=outcome.zone_base,
                label=label,
            )
            for zone, label in zip(outcome.bypassed_zones, area_labels, strict=True)
        ]
        areas.append(
            {
                "entity_id": entity_id,
                "area_id": area_id,
                "name": outcome.area_name,
                "result": outcome.result,
                "bypassed_zones": zones,
            }
        )
        all_zones.extend(zones)
        labels.extend(area_labels)
    return {
        "mode": mode_name,
        "any_bypassed": bool(all_zones),
        "bypassed_zone_labels": labels,
        "bypassed_zones": all_zones,
        "areas": areas,
    }


def _validate_alarm_panel_targets(
    hass: HomeAssistant, entity_ids: Sequence[str]
) -> None:
    """Reject the whole service call when any selected alarm area is invalid."""
    for entity_id in entity_ids:
        _entity_runtime_data(hass, entity_id, Platform.ALARM_CONTROL_PANEL)


async def _arm_automatic_failed_area_name(hass: HomeAssistant, entity_id: str) -> str:
    """Return the panel area name for a multi-failure summary line."""
    try:
        entity_entry, runtime_data, _config_id = _entity_runtime_data(
            hass, entity_id, Platform.ALARM_CONTROL_PANEL
        )
    except HomeAssistantError:
        return entity_id
    area_id = _area_id_from_unique_id(entity_entry.unique_id, entity_id=entity_id)
    phrase = area_automatic_phrase(
        area_id,
        runtime_data.coordinator.get_snapshot(),
        entity_name=entity_entry.name or entity_entry.original_name,
    )
    return await async_arm_automatic_multi_failed_area_label(hass, phrase)


def _same_user_refusal(failures: list[HomeAssistantError]) -> bool:
    """Return True when every failure is the same user refusal (same key)."""
    keys = {
        err.translation_key if code_rejected_error(err) is err else None
        for err in failures
    }
    return len(keys) == 1 and None not in keys


def _config_entry_id(entity_entry: er.RegistryEntry, entity_id: str) -> str:
    """Return the config entry id for an entity registry entry."""
    config_entry_id = entity_entry.config_entry_id
    if config_entry_id is None:
        raise service_validation_error(
            translation_key="entity_not_linked",
            translation_placeholders={"entity_id": entity_id},
        )
    return config_entry_id


def _entity_ids_from_service_call(
    hass: HomeAssistant, call: ServiceCall, platform: Platform
) -> list[str]:
    """
    Extract target entity IDs from a service call.

    Entities named directly are all kept (a wrong one is reported). Entities
    reached through a device or area target are kept only for this platform:
    since E2 an area device holds both its alarm panel and its zones.
    """
    selection = TargetSelection(call.data)
    _reject_panel_device_target(hass, call, selection)
    referenced = async_extract_referenced_entity_ids(hass, selection)
    registry = er.async_get(hass)
    indirect = {
        entity_id
        for entity_id in referenced.indirectly_referenced
        if (entity_entry := registry.async_get(entity_id)) is not None
        and entity_entry.platform == DOMAIN
        and entity_entry.domain == platform
    }
    return sorted(referenced.referenced | indirect)


def _reject_panel_device_target(
    hass: HomeAssistant, call: ServiceCall, selection: TargetSelection
) -> None:
    """
    Reject a call that names an Elk E27 panel device as a device target.

    A panel device could stand for every area on the panel, so one ambiguous
    target would arm or bypass the whole panel. The whole call is rejected
    before any command, even when other targets in it are valid. Only devices
    named directly count, including the devices a named composite device id
    was split into, because HA resolves such an id to those devices. Devices
    reached through an area, floor or label target resolve as before, and a
    panel device of an entry that isn't loaded falls through to the usual
    target checks.
    """
    panel_device_ids = {
        entry.runtime_data.coordinator.panel_device_id
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
    }
    registry = dr.async_get(hass)
    named = set(selection.device_ids)
    named.update(
        device.id
        for device_id in selection.device_ids
        for device in registry.async_get_devices_for_composite_device_id(device_id)
    )
    if named & panel_device_ids:
        raise service_validation_error(
            translation_key="panel_device_target",
            translation_placeholders={"service": call.service},
        )


async def _async_arm_automatic_entity(
    hass: HomeAssistant,
    entity_id: str,
    mode_name: str,
    code: str,
) -> _ArmAutomaticAreaOutcome:
    """Handle the automatic arming service for one entity."""
    entity_entry, runtime_data, config_id = _entity_runtime_data(
        hass, entity_id, Platform.ALARM_CONTROL_PANEL
    )
    area_id = _area_id_from_unique_id(entity_entry.unique_id, entity_id=entity_id)
    coordinator = runtime_data.coordinator
    zone_base = unique_base(
        coordinator,
        cast("Elke27ConfigEntry", hass.config_entries.async_get_entry(config_id)),
    )
    attempted: list[ZoneState] = []
    arm_sent: list[bool] = []

    async def _run() -> _ArmAutomaticAreaOutcome:
        # Serialize the whole bypass, arm and rollback sequence for this area so
        # a concurrent call cannot roll back bypasses another call relies on.
        area_lock = coordinator.area_arm_lock(area_id)
        lock_was_contended = area_lock.locked()
        # No await may be added between locked() and async with below.
        async with area_lock:
            return await _async_arm_automatic_locked(
                hass,
                entity_entry,
                runtime_data,
                entity_id,
                area_id,
                mode_name,
                code,
                attempted=attempted,
                arm_sent=arm_sent,
                lock_was_contended=lock_was_contended,
            )

    # Run each area in its own task, tracked on the coordinator (from before the lock
    # is taken), so a disarm of this area can cancel it, queued or running,
    # without touching other areas in the same call.
    task = asyncio.create_task(_run(), name=f"elke27 arm automatic area {area_id}")
    coordinator.register_arm_automatic(area_id, task)
    try:
        outcome = await asyncio.shield(task)
    except asyncio.CancelledError:
        if not coordinator.cancelled_by_disarm(task):
            task.cancel()
            raise
        # Disarm wins: send nothing more (no rollback, no arm) and report.
        _async_report_arm_automatic_failure(
            hass,
            entity_id=entity_id,
            area_id=area_id,
            stage=STAGE_CANCELLED,
            reason="cancelled by a disarm of this area",
            zone=None,
            bypassed_zones=attempted,
            config_entry_id=_config_entry_id(entity_entry, entity_id),
            arm_sent=bool(arm_sent),
            entity_name=entity_entry.name or entity_entry.original_name,
            snapshot=coordinator.get_snapshot(),
            mode_name=mode_name,
            coordinator=coordinator,
        )
        raise arm_automatic_cancelled_error(
            area_id,
            coordinator.get_snapshot(),
            entity_name=entity_entry.name or entity_entry.original_name,
            bypassed_zones=attempted,
            arm_sent=bool(arm_sent),
        ) from None
    finally:
        coordinator.unregister_arm_automatic(area_id, task)
    return dataclasses.replace(
        outcome,
        area_name=_arm_automatic_area_name(coordinator, entity_entry, area_id),
        zone_base=zone_base,
    )


async def _async_arm_automatic_locked(
    hass: HomeAssistant,
    entity_entry: er.RegistryEntry,
    runtime_data: Elke27RuntimeData,
    entity_id: str,
    area_id: int,
    mode_name: str,
    code: str,
    *,
    attempted: list[ZoneState],
    arm_sent: list[bool],
    lock_was_contended: bool,
) -> _ArmAutomaticAreaOutcome:
    """Bypass, arm and (on a definitive refusal) roll back one area."""
    coordinator = runtime_data.coordinator

    async def _gate() -> None:
        # Pause before every command while a disarm of this area is pending.
        await coordinator.async_wait_disarm_clear(area_id)

    async def _fail(
        stage: str,
        reason: str,
        *,
        zone: ZoneState | None = None,
        bypassed: Sequence[ZoneState] = (),
        cause: Exception | None,
    ) -> NoReturn:
        # Definitive refusal: undo this call's bypasses, one un-bypass per
        # zone, never retried.
        rolled_back, still_bypassed = await coordinator.async_rollback_bypasses(
            tuple(bypassed), code, gate=_gate
        )
        pin_required = reason == PIN_REQUIRED_REASON or (
            isinstance(cause, ZoneBypassFailedError)
            and zone_bypass_failed_pin_required(cause)
        )
        _async_report_arm_automatic_failure(
            hass,
            entity_id=entity_id,
            area_id=area_id,
            stage=stage,
            reason=reason,
            zone=zone,
            bypassed_zones=bypassed,
            rolled_back_zones=rolled_back,
            still_bypassed_zones=still_bypassed,
            config_entry_id=_config_entry_id(entity_entry, entity_id),
            entity_name=entity_entry.name or entity_entry.original_name,
            snapshot=coordinator.get_snapshot(),
            mode_name=mode_name,
            coordinator=coordinator,
            pin_required=pin_required,
        )
        rejected = code_rejected_error(cause) if cause is not None else None
        if rejected is not None:
            # A rejected code is a user error: reported above, raised as is.
            if still_bypassed:
                _LOGGER.warning(
                    "Code rejected; zones still bypassed after rollback: %s",
                    ", ".join(str(item.zone_id) for item in still_bypassed),
                )
            raise rejected
        err = arm_automatic_not_armed_error(
            area_id,
            coordinator.get_snapshot(),
            entity_name=entity_entry.name or entity_entry.original_name,
            reason=reason,
            zone=zone,
            rolled_back_zones=rolled_back,
            still_bypassed_zones=still_bypassed,
            pin_required=pin_required,
        )
        raise err from cause

    def _uncertain(
        reason: str, bypassed: Sequence[ZoneState], cause: Exception
    ) -> NoReturn:
        # The panel may have armed: leave the bypasses in place and say so.
        _async_report_arm_automatic_failure(
            hass,
            entity_id=entity_id,
            area_id=area_id,
            stage=STAGE_ARM_UNCERTAIN,
            reason=reason,
            zone=None,
            bypassed_zones=bypassed,
            still_bypassed_zones=bypassed,
            config_entry_id=_config_entry_id(entity_entry, entity_id),
            entity_name=entity_entry.name or entity_entry.original_name,
            snapshot=coordinator.get_snapshot(),
            mode_name=mode_name,
            coordinator=coordinator,
        )
        raise arm_automatic_uncertain_error(
            area_id,
            coordinator.get_snapshot(),
            entity_name=entity_entry.name or entity_entry.original_name,
            bypassed_zones=bypassed,
        ) from cause

    # Read the live client snapshot inside the lock, not the debounced
    # coordinator copy, so an earlier call's bypasses and arming are seen.
    async def _panel_reports_armed() -> tuple[PanelSnapshot | None, bool | None]:
        if lock_was_contended:
            _snap, armed = await coordinator.async_poll_until_area_armed(
                area_id, gate=_gate
            )
            if armed:
                return _snap, True
            return await coordinator.async_refresh_area_state(area_id)
        return await coordinator.async_refresh_area_state(area_id)

    async def _already_armed(
        reason: str, bypassed: Sequence[ZoneState], cause: Exception
    ) -> _ArmAutomaticAreaOutcome:
        # Poll until the panel reports armed; never trust the cache on a failed read.
        _fresh, armed = await coordinator.async_poll_until_area_armed(
            area_id, gate=_gate
        )
        if armed:
            _LOGGER.info(
                "Area %s is already armed (panel said: %s); automatic arming skipped",
                area_id,
                reason,
            )
            return _ArmAutomaticAreaOutcome(
                area_id, RESULT_ALREADY_ARMED, tuple(bypassed)
            )
        _uncertain(reason, bypassed, cause)

    # area_get_status can lag after a queued call armed this area; poll only then.
    snapshot, skip_reply = await _panel_reports_armed()
    if skip_reply is True:
        _LOGGER.debug(
            "Area %s is already armed or arming; automatic arming skipped", area_id
        )
        return _ArmAutomaticAreaOutcome(area_id, RESULT_ALREADY_ARMED, ())
    if snapshot is None:
        await _fail("arm", ARM_NOT_SENT_REASON, cause=None)
    try:
        bypassed = await coordinator.async_bypass_faulted_zones(
            area_id,
            snapshot,
            code,
            attempted=attempted,
            gate=_gate,
            raise_code_rejected=False,
        )
    except ZoneBypassFailedError as err:
        if is_already_armed_refusal(err):
            # 11028: the area is armed after all (a stale snapshot). Never roll
            # back here: an armed area may rely on every bypass.
            return await _already_armed(err.reason, err.bypassed_zones, err)
        await _fail(
            "bypass", err.reason, zone=err.zone, bypassed=err.bypassed_zones, cause=err
        )

    await _gate()
    arm_sent.append(True)
    try:
        sent = await coordinator.async_arm_area(
            area_id,
            _service_mode_to_arm_mode(mode_name),
            code,
            auto_stay_cancel=True,
            exit_delay_cancel=True,
        )
    except Elke27PinRequiredError as err:
        await _fail("arm", PIN_REQUIRED_REASON, bypassed=bypassed, cause=err)
    except HomeAssistantError as err:
        rejected = code_rejected_error(err)
        if rejected is not None:
            # A rejected code is a user error: undo, report, then raise it as is.
            await _fail("arm", str(rejected), bypassed=bypassed, cause=err)
        # "Already armed" means the area may rely on these bypasses: keep them.
        if is_already_armed_refusal(err):
            return await _already_armed(str(err), bypassed, err)
        if not is_definitive_refusal(err):
            _uncertain(str(err), bypassed, err)
        await _fail("arm", str(err), bypassed=bypassed, cause=err)
    if not sent:
        # False means the command was never sent (no client), so it is definitive.
        await _fail("arm", ARM_NOT_SENT_REASON, bypassed=bypassed, cause=None)
    return _ArmAutomaticAreaOutcome(area_id, RESULT_ARMED, tuple(bypassed))


@callback
def _async_report_arm_automatic_failure(
    hass: HomeAssistant,
    *,
    entity_id: str,
    area_id: int,
    stage: str,
    reason: str,
    zone: ZoneState | None,
    bypassed_zones: Sequence[ZoneState],
    rolled_back_zones: Sequence[ZoneState] = (),
    still_bypassed_zones: Sequence[ZoneState] = (),
    config_entry_id: str,
    arm_sent: bool = False,
    entity_name: str | None = None,
    snapshot: PanelSnapshot | None = None,
    mode_name: str,
    coordinator: Elke27DataUpdateCoordinator,
    pin_required: bool = False,
) -> None:
    """
    Fire an event on every automatic arming failure; raise a Repairs issue if needed.

    The Repairs issue opens only while zones this call bypassed may still be
    bypassed. A failure that changed nothing, or whose rollback restored every
    zone, raises its error and fires the event but leaves no issue.
    """
    uncertain = stage == STAGE_ARM_UNCERTAIN
    if stage == STAGE_CANCELLED:
        err = arm_automatic_cancelled_error(
            area_id,
            snapshot,
            entity_name=entity_name,
            bypassed_zones=bypassed_zones,
            arm_sent=arm_sent,
        )
        leftover = bypassed_zones
    elif uncertain:
        err = arm_automatic_uncertain_error(
            area_id,
            snapshot,
            entity_name=entity_name,
            bypassed_zones=bypassed_zones,
        )
        leftover = bypassed_zones
    else:
        err = arm_automatic_not_armed_error(
            area_id,
            snapshot,
            entity_name=entity_name,
            reason=reason,
            zone=zone,
            rolled_back_zones=rolled_back_zones,
            still_bypassed_zones=still_bypassed_zones,
            pin_required=pin_required,
        )
        leftover = still_bypassed_zones
    translation_key = cast("str", err.translation_key)
    placeholders = dict(err.translation_placeholders or {})
    leftover_ids = [item.zone_id for item in leftover]
    if leftover_ids:
        notify_arm_automatic_failure(
            hass,
            config_entry_id=config_entry_id,
            area_id=area_id,
            translation_key=translation_key,
            translation_placeholders=placeholders,
            leftover_zones=leftover,
            requested_mode=_service_mode_to_arm_mode(mode_name).value,
        )
        coordinator.note_arm_automatic_issue(area_id, leftover_ids)
    hass.bus.async_fire(
        EVENT_ARM_AUTOMATIC_FAILED,
        {
            "entity_id": entity_id,
            ATTR_AREA_ID: area_id,
            ATTR_STAGE: stage,
            ATTR_OUTCOME: OUTCOME_UNKNOWN if uncertain else OUTCOME_NOT_ARMED,
            ATTR_ZONE_ID: zone.zone_id if zone is not None else None,
            ATTR_REASON: reason,
            ATTR_BYPASSED_ZONE_IDS: [item.zone_id for item in bypassed_zones],
            ATTR_ROLLED_BACK_ZONE_IDS: [item.zone_id for item in rolled_back_zones],
            ATTR_STILL_BYPASSED_ZONE_IDS: [
                item.zone_id for item in still_bypassed_zones
            ],
        },
    )


_ENTITY_INVALID_KEY = {
    Platform.ALARM_CONTROL_PANEL: "entity_invalid_area",
    Platform.BINARY_SENSOR: "entity_invalid_zone",
}


def _entity_runtime_data(
    hass: HomeAssistant, entity_id: str, platform: Platform
) -> tuple[er.RegistryEntry, Elke27RuntimeData, str]:
    """Return the registry entry and loaded runtime data for an Elke27 entity."""
    entity_entry = er.async_get(hass).async_get(entity_id)
    if (
        entity_entry is None
        or entity_entry.platform != DOMAIN
        or entity_entry.domain != platform
    ):
        raise service_validation_error(
            translation_key=_ENTITY_INVALID_KEY[platform],
            translation_placeholders={"entity_id": entity_id},
        )

    config_entry = hass.config_entries.async_get_entry(
        _config_entry_id(entity_entry, entity_id)
    )
    if config_entry is None:
        raise service_validation_error(
            translation_key="entity_not_linked",
            translation_placeholders={"entity_id": entity_id},
        )
    if config_entry.state is not ConfigEntryState.LOADED:
        raise service_validation_error(
            translation_key="config_entry_not_loaded",
            translation_placeholders={"entity_id": entity_id},
        )

    return (
        entity_entry,
        config_entry.runtime_data,
        _config_entry_id(entity_entry, entity_id),
    )


type _AreaLockSpec = tuple[str, Elke27DataUpdateCoordinator, int]


@contextlib.asynccontextmanager
async def _async_area_arm_locks(
    specs: Sequence[_AreaLockSpec],
) -> AsyncIterator[None]:
    """Acquire every area lock in sorted order; release in reverse on exit."""
    if not specs:
        yield
        return
    async with contextlib.AsyncExitStack() as stack:
        for _entry_id, coordinator, area_id in sorted(
            specs, key=lambda item: (item[0], item[2])
        ):
            await stack.enter_async_context(coordinator.area_arm_lock(area_id))
        yield


async def _async_raise_zone_bypass_failure(
    hass: HomeAssistant,
    zone: ZoneState,
    *,
    reason: str = "",
    pending: list[ZoneBypassTarget],
    code: str,
    bypass: bool,
    cause: HomeAssistantError | Elke27PinRequiredError | None,
) -> NoReturn:
    """
    Undo every pending zone, then raise the service failure.

    ``pending`` holds the zones whose write was acknowledged and those whose
    outcome is unknown. It is emptied before the undo starts, so a zone is never
    undone twice. The undo, the panel read and the Repairs issue are the same on
    every exit; only the error raised differs.
    """
    undo = tuple(pending)
    pending.clear()
    outcome = ZoneBypassOutcome()
    if undo:
        outcome = await async_complete_despite_cancel(
            hass, async_undo_zone_bypass(undo, code, bypass=bypass)
        )
    rejected = code_rejected_error(cause) if cause is not None else None
    if rejected is not None:
        raise rejected
    if cause is None:
        if undo:
            raise _zone_bypass_failure_error(
                zone,
                str(
                    homeassistant_error(translation_key="zone_bypass_not_acknowledged")
                ),
                outcome,
                bypass=bypass,
                acknowledged=False,
            )
        raise homeassistant_error(translation_key="zone_bypass_not_acknowledged")
    if isinstance(cause, Elke27PinRequiredError):
        raise pin_required_error(ZONE_BYPASS_PIN_ACTION) from cause
    if undo:
        raise _zone_bypass_failure_error(
            zone, reason, outcome, bypass=bypass, acknowledged=True
        ) from cause
    raise cause


def _zone_bypass_failure_error(
    zone: ZoneState,
    reason: str,
    outcome: ZoneBypassOutcome,
    *,
    bypass: bool,
    acknowledged: bool,
) -> HomeAssistantError:
    if outcome.unconfirmed:
        return zone_bypass_unconfirmed_error(
            zone,
            reason,
            outcome.restored,
            outcome.still_changed,
            outcome.unconfirmed,
            bypass=bypass,
        )
    if acknowledged:
        return zone_bypass_service_failed_error(
            zone, reason, outcome.restored, outcome.still_changed, bypass=bypass
        )
    return zone_bypass_unacknowledged_failed_error(
        zone, outcome.restored, outcome.still_changed, bypass=bypass
    )


def _zone_from_coordinator(
    coordinator: Elke27DataUpdateCoordinator, zone_id: int
) -> ZoneState | None:
    snapshot = coordinator.get_snapshot()
    if snapshot is None:
        return None
    return snapshot.zones.get(zone_id)


async def _async_handle_zone_bypass(hass: HomeAssistant, call: ServiceCall) -> None:
    """
    Bypass or un-bypass the targeted Elke27 zones.

    When a write fails, every zone that may have changed is written back before
    the original error is raised, because that error is what the caller must
    see. A failure of the write-back itself is only logged, never raised, so it
    cannot replace the original error. Zones left changed are raised as a
    Repairs issue only when the write-back reaches
    ``async_report_still_changed_zones``; a write-back that fails before that
    point leaves a log entry and no issue.
    """
    code = call.data[ATTR_CODE]
    bypass = call.data[ATTR_BYPASS]
    validated_pin(code)

    entity_ids = _entity_ids_from_service_call(hass, call, Platform.BINARY_SENSOR)
    if not entity_ids:
        raise service_validation_error(translation_key="no_zone_target")

    resolved: list[ZoneBypassTarget] = []
    for entity_id in entity_ids:
        entity_entry, runtime_data, entry_id = _entity_runtime_data(
            hass, entity_id, Platform.BINARY_SENSOR
        )
        zone_id = _numeric_id_from_unique_id(
            entity_entry.unique_id, "zone", entity_id=entity_id
        )
        snapshot = runtime_data.coordinator.get_snapshot()
        zone = snapshot.zones.get(zone_id) if snapshot is not None else None
        if zone is None:
            raise service_validation_error(
                translation_key="zone_not_found",
                translation_placeholders={
                    "zone": zone_display_label(
                        zone_id=zone_id,
                        name=entity_entry.name or entity_entry.original_name,
                    )
                },
            )
        resolved.append((zone, runtime_data, entry_id, entity_id))

    seen: set[tuple[str, int]] = set()
    targets: list[ZoneBypassTarget] = []
    for zone, runtime_data, entry_id, entity_id in resolved:
        key = (entry_id, zone.zone_id)
        if key in seen:
            continue
        seen.add(key)
        targets.append((zone, runtime_data, entry_id, entity_id))

    if not targets:
        return

    lock_specs: list[_AreaLockSpec] = []
    seen_locks: set[tuple[str, int]] = set()
    for zone, runtime_data, entry_id, _entity_id in targets:
        if zone.area_id is None:
            continue
        lock_key = (entry_id, zone.area_id)
        if lock_key in seen_locks:
            continue
        seen_locks.add(lock_key)
        lock_specs.append((entry_id, runtime_data.coordinator, zone.area_id))

    pending: list[ZoneBypassTarget] = []
    restored_by_entry: dict[str, list[int]] = {}
    async with _async_area_arm_locks(lock_specs):
        try:
            await _async_bypass_targets(
                hass,
                targets,
                pending=pending,
                restored_by_entry=restored_by_entry,
                code=code,
                bypass=bypass,
            )
        except BaseException:
            undo = tuple(pending)
            pending.clear()
            if undo:
                try:
                    await async_complete_despite_cancel(
                        hass, async_undo_zone_bypass(undo, code, bypass=bypass)
                    )
                except Exception as err:
                    _LOGGER.warning(
                        "Zone bypass undo failed for zones %s: %s",
                        ", ".join(str(zone.zone_id) for zone, *_rest in undo),
                        type(err).__name__,
                        exc_info=True,
                    )
            raise

    for entry_id, zone_ids in restored_by_entry.items():
        async_clear_zones_from_still_changed_issues(hass, entry_id, zone_ids)


async def _async_bypass_targets(
    hass: HomeAssistant,
    targets: Sequence[ZoneBypassTarget],
    *,
    pending: list[ZoneBypassTarget],
    restored_by_entry: dict[str, list[int]],
    code: str,
    bypass: bool,
) -> None:
    """
    Write each target in order, recording every zone that may have changed.

    A zone joins ``pending`` before its write is sent and leaves it only when
    the write is known not to have changed the panel: the panel refused it, no
    code was supplied, the command failed to authenticate or was never sent.
    """
    for cached_zone, runtime_data, entry_id, entity_id in targets:
        coordinator = runtime_data.coordinator
        zone = _zone_from_coordinator(coordinator, cached_zone.zone_id)
        if zone is None:
            gone = homeassistant_error(
                translation_key="zone_not_found",
                translation_placeholders={"zone": zone_bypass_label(cached_zone)},
            )
            await _async_raise_zone_bypass_failure(
                hass,
                cached_zone,
                reason=str(gone),
                pending=pending,
                code=code,
                bypass=bypass,
                cause=gone,
            )
        if zone.bypassed is bypass:
            restored_by_entry.setdefault(entry_id, []).append(zone.zone_id)
            continue
        pending.append((zone, runtime_data, entry_id, entity_id))
        try:
            acknowledged = await coordinator.async_set_zone_bypass(
                zone.zone_id, bypassed=bypass, pin=code
            )
        except HomeAssistantError as err:
            if not is_outcome_unknown_failure(err):
                pending.pop()
            await _async_raise_zone_bypass_failure(
                hass,
                zone,
                reason=str(err),
                pending=pending,
                code=code,
                bypass=bypass,
                cause=err,
            )
        except Elke27PinRequiredError as err:
            pending.pop()
            await _async_raise_zone_bypass_failure(
                hass,
                zone,
                pending=pending,
                code=code,
                bypass=bypass,
                cause=err,
            )
        if not acknowledged:
            pending.pop()
            await _async_raise_zone_bypass_failure(
                hass,
                zone,
                pending=pending,
                code=code,
                bypass=bypass,
                cause=None,
            )
        restored_by_entry.setdefault(entry_id, []).append(zone.zone_id)


def _service_mode_to_arm_mode(mode_name: str) -> ArmMode:
    """Map service mode names to library arm modes."""
    if mode_name == "away":
        return ArmMode.ARMED_AWAY
    if mode_name == "home":
        return ArmMode.ARMED_STAY
    raise arm_mode_not_supported_validation()


def _area_id_from_unique_id(unique_id: str, *, entity_id: str) -> int:
    """Extract an area ID from an Elke27 alarm entity unique ID."""
    return _numeric_id_from_unique_id(unique_id, "area", entity_id=entity_id)


def _numeric_id_from_unique_id(unique_id: str, kind: str, *, entity_id: str) -> int:
    """
    Extract the numeric ID from an Elke27 ``<base>:<id>`` unique ID.

    The caller has already checked the entity's platform, so the kind
    (area or zone) is known; ``kind`` selects the invalid-entity message.
    """
    if ":" not in unique_id:
        if kind == "area":
            raise service_validation_error(
                translation_key="entity_invalid_area",
                translation_placeholders={"entity_id": entity_id},
            )
        raise service_validation_error(
            translation_key="entity_invalid_zone",
            translation_placeholders={"entity_id": entity_id},
        )
    id_str = unique_id.rsplit(":", 1)[1]
    try:
        return int(id_str)
    except ValueError as err:
        if kind == "area":
            raise service_validation_error(
                translation_key="entity_invalid_area",
                translation_placeholders={"entity_id": entity_id},
            ) from err
        raise service_validation_error(
            translation_key="entity_invalid_zone",
            translation_placeholders={"entity_id": entity_id},
        ) from err
