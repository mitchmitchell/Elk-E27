"""Translated errors for automatic arming (no English built in placeholders)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from elke27_lib import PanelSnapshot, ZoneState  # noqa: TC002 -- HA entity paths use library snapshot types

from homeassistant.helpers import translation

from .arming import (
    PIN_REQUIRED_REASON,
    AreaPhrase,
    ZoneBypassFailedError,
    ZonePhrase,
    area_automatic_phrase,
    zone_automatic_phrase,
    zone_bypass_label,
    zone_number_list,
)
from .const import DOMAIN
from .errors import (
    PinAction,
    homeassistant_error,
    pin_required_error,
    service_validation_error,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from homeassistant.core import HomeAssistant
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

ARM_NOT_SENT_REASON = "the arm command was not sent (the panel is not connected)"

ARM_AUTOMATIC_MULTI_FAILED_AREA_UNNAMED = "arm_automatic_multi_failed_area_unnamed"


def _arm_key(base: str, area: AreaPhrase, zone: ZonePhrase | None) -> str:
    if zone is None:
        return f"{base}_{'named' if area.named else 'unnamed'}"
    area_part = "named" if area.named else "unnamed"
    zone_part = "named" if zone.named else "unnamed"
    return f"{base}_{area_part}_zone_{zone_part}"


def _area_placeholders(area: AreaPhrase) -> dict[str, str]:
    if area.named:
        return {"area_name": area.name, "area_number": area.number}
    return {"area_number": area.number}


def _zone_placeholders(zone: ZonePhrase) -> dict[str, str]:
    if zone.named:
        return {"zone_name": zone.name, "zone_number": zone.number}
    return {"zone_number": zone.number}


def _translated_error(key: str, placeholders: dict[str, str]) -> HomeAssistantError:
    return homeassistant_error(
        translation_key=key, translation_placeholders=placeholders
    )


def _translated_validation_error(
    key: str, placeholders: dict[str, str]
) -> ServiceValidationError:
    return service_validation_error(
        translation_key=key, translation_placeholders=placeholders
    )


def arm_automatic_not_armed_error(
    area_id: int,
    snapshot: PanelSnapshot | None,
    *,
    entity_name: str | None,
    reason: str,
    zone: ZoneState | None,
    rolled_back_zones: Sequence[ZoneState],
    still_bypassed_zones: Sequence[ZoneState],
    pin_required: bool,
) -> HomeAssistantError | ServiceValidationError:
    """Return the translated error when automatic arming did not arm an area."""
    area = area_automatic_phrase(area_id, snapshot, entity_name=entity_name)
    zone_phrase = zone_automatic_phrase(zone) if zone is not None else None
    cleared = zone_number_list(list(rolled_back_zones))
    still = zone_number_list(list(still_bypassed_zones))
    placeholders = _area_placeholders(area)

    if pin_required:
        if still:
            if cleared:
                key = _arm_key(
                    "arm_automatic_not_armed_pin_required_still_bypassed_partial_rollback",
                    area,
                    None,
                )
                ph = {
                    **placeholders,
                    "cleared_zone_numbers": cleared,
                    "still_bypassed_zone_numbers": still,
                }
            else:
                key = _arm_key(
                    "arm_automatic_not_armed_pin_required_still_bypassed", area, None
                )
                ph = {**placeholders, "still_bypassed_zone_numbers": still}
            return _translated_validation_error(key, ph)
        if cleared:
            key = _arm_key(
                "arm_automatic_not_armed_pin_required_rolled_back", area, None
            )
            return _translated_validation_error(
                key, {**placeholders, "cleared_zone_numbers": cleared}
            )
        action: PinAction = "arm"
        return pin_required_error(action)

    if reason == ARM_NOT_SENT_REASON:
        if still and cleared:
            key = _arm_key(
                "arm_automatic_not_armed_disconnected_partial_rollback", area, None
            )
            ph = {
                **placeholders,
                "cleared_zone_numbers": cleared,
                "still_bypassed_zone_numbers": still,
            }
        elif still:
            key = _arm_key(
                "arm_automatic_not_armed_disconnected_still_bypassed", area, None
            )
            ph = {**placeholders, "still_bypassed_zone_numbers": still}
        elif cleared:
            key = _arm_key(
                "arm_automatic_not_armed_disconnected_rolled_back", area, None
            )
            ph = {**placeholders, "cleared_zone_numbers": cleared}
        else:
            key = _arm_key("arm_automatic_not_armed_disconnected", area, None)
            ph = placeholders
        return _translated_error(key, ph)

    if zone_phrase is not None and reason == "bypass was not acknowledged.":
        if still and cleared:
            key = _arm_key(
                "arm_automatic_not_armed_bypass_unconfirmed_partial_rollback",
                area,
                zone_phrase,
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "cleared_zone_numbers": cleared,
                "still_bypassed_zone_numbers": still,
            }
        elif still:
            key = _arm_key(
                "arm_automatic_not_armed_bypass_unconfirmed_still_bypassed",
                area,
                zone_phrase,
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "still_bypassed_zone_numbers": still,
            }
        elif cleared:
            key = _arm_key(
                "arm_automatic_not_armed_bypass_unconfirmed_rolled_back",
                area,
                zone_phrase,
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "cleared_zone_numbers": cleared,
            }
        else:
            key = _arm_key(
                "arm_automatic_not_armed_bypass_unconfirmed", area, zone_phrase
            )
            ph = {**placeholders, **_zone_placeholders(zone_phrase)}
        return _translated_error(key, ph)

    if zone_phrase is not None:
        if still and cleared:
            key = _arm_key(
                "arm_automatic_not_armed_zone_partial_rollback", area, zone_phrase
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "cleared_zone_numbers": cleared,
                "still_bypassed_zone_numbers": still,
            }
        elif still:
            key = _arm_key(
                "arm_automatic_not_armed_zone_still_bypassed", area, zone_phrase
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "still_bypassed_zone_numbers": still,
            }
        elif cleared:
            key = _arm_key(
                "arm_automatic_not_armed_zone_rolled_back", area, zone_phrase
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "cleared_zone_numbers": cleared,
            }
        else:
            key = _arm_key("arm_automatic_not_armed_zone", area, zone_phrase)
            ph = {**placeholders, **_zone_placeholders(zone_phrase)}
        return _translated_error(key, ph)

    if still and cleared:
        key = _arm_key("arm_automatic_not_armed_refused_partial_rollback", area, None)
        ph = {
            **placeholders,
            "cleared_zone_numbers": cleared,
            "still_bypassed_zone_numbers": still,
        }
        return _translated_error(key, ph)
    if still:
        key = _arm_key("arm_automatic_not_armed_refused_still_bypassed", area, None)
        ph = {**placeholders, "still_bypassed_zone_numbers": still}
        return _translated_error(key, ph)
    if cleared:
        key = _arm_key("arm_automatic_not_armed_refused_rolled_back", area, None)
        ph = {**placeholders, "cleared_zone_numbers": cleared}
        return _translated_error(key, ph)
    key = _arm_key("arm_automatic_not_armed_refused", area, None)
    return _translated_error(key, placeholders)


def arm_automatic_uncertain_error(
    area_id: int,
    snapshot: PanelSnapshot | None,
    *,
    entity_name: str | None,
    bypassed_zones: Sequence[ZoneState],
) -> HomeAssistantError:
    """Return the translated error when the arm result is unknown."""
    area = area_automatic_phrase(area_id, snapshot, entity_name=entity_name)
    placeholders = _area_placeholders(area)
    if bypassed_zones:
        key = _arm_key("arm_automatic_uncertain_with_bypasses", area, None)
        placeholders = {
            **placeholders,
            "bypassed_zone_numbers": zone_number_list(list(bypassed_zones)),
        }
        return _translated_error(key, placeholders)
    key = _arm_key("arm_automatic_uncertain", area, None)
    return _translated_error(key, placeholders)


def arm_automatic_cancelled_error(
    area_id: int,
    snapshot: PanelSnapshot | None,
    *,
    entity_name: str | None,
    bypassed_zones: Sequence[ZoneState],
    arm_sent: bool,
) -> HomeAssistantError:
    """Return the translated error when a disarm cancels automatic arming."""
    area = area_automatic_phrase(area_id, snapshot, entity_name=entity_name)
    placeholders = _area_placeholders(area)
    if not bypassed_zones:
        key = _arm_key("arm_automatic_cancelled", area, None)
        return _translated_error(key, placeholders)
    placeholders = {
        **placeholders,
        "bypassed_zone_numbers": zone_number_list(list(bypassed_zones)),
    }
    if arm_sent:
        key = _arm_key("arm_automatic_cancelled_arm_sent", area, None)
        return _translated_error(key, placeholders)
    key = _arm_key("arm_automatic_cancelled_bypasses", area, None)
    return _translated_error(key, placeholders)


async def async_arm_automatic_multi_failed_area_label(
    hass: HomeAssistant,
    area: AreaPhrase,
) -> str:
    """Return one area label for the combined multi-failure summary."""
    if area.named:
        return area.name
    translations = await translation.async_get_translations(
        hass,
        hass.config.language,
        "exceptions",
        integrations=[DOMAIN],
    )
    localize_key = (
        f"component.{DOMAIN}.exceptions."
        f"{ARM_AUTOMATIC_MULTI_FAILED_AREA_UNNAMED}.message"
    )
    message = translations[localize_key]
    return message.format(**_area_placeholders(area))


def arm_automatic_multi_failed_error(
    failed_area_names: Sequence[str],
    failed_count: int,
    total_count: int,
) -> HomeAssistantError:
    """Return the translated error when several areas fail automatic arming."""
    key = "arm_automatic_multi_failed"
    placeholders = {
        "failed_count": str(failed_count),
        "total_count": str(total_count),
        "failed_area_names": ", ".join(failed_area_names),
    }
    return _translated_error(key, placeholders)


def zone_bypass_failed_pin_required(err: ZoneBypassFailedError) -> bool:
    """Return True when a bypass failure is missing a user code."""
    return err.pin_required or err.reason == PIN_REQUIRED_REASON


_UNCONFIRMED_KEYS = {
    (False, False, True): "zone_bypass_failed_unconfirmed",
    (True, False, True): "zone_bypass_failed_restored_unconfirmed",
    (False, True, True): "zone_bypass_failed_still_bypassed_unconfirmed",
    (True, True, True): "zone_bypass_failed_restored_still_bypassed_unconfirmed",
    (False, False, False): "zone_bypass_failed_unconfirmed",
    (True, False, False): "zone_bypass_failed_restored_unconfirmed",
    (False, True, False): "zone_bypass_failed_still_unbypassed_unconfirmed",
    (True, True, False): "zone_bypass_failed_restored_still_unbypassed_unconfirmed",
}


def zone_bypass_unconfirmed_error(
    zone: ZoneState,
    reason: str,
    rolled_back_zones: Sequence[ZoneState],
    still_changed_zones: Sequence[ZoneState],
    unconfirmed_zones: Sequence[ZoneState],
    *,
    bypass: bool,
) -> HomeAssistantError:
    """Return the translated error when some zones could not be read back."""
    placeholders = {
        "zone": zone_bypass_label(zone),
        "reason": reason,
        "unconfirmed_zone_numbers": zone_number_list(list(unconfirmed_zones)),
    }
    if rolled_back_zones:
        placeholders["rolled_back_zone_numbers"] = zone_number_list(
            list(rolled_back_zones)
        )
    if still_changed_zones:
        still_ph_key = (
            "still_bypassed_zone_numbers" if bypass else "still_unbypassed_zone_numbers"
        )
        placeholders[still_ph_key] = zone_number_list(list(still_changed_zones))
    key = _UNCONFIRMED_KEYS[
        (bool(rolled_back_zones), bool(still_changed_zones), bypass)
    ]
    return _translated_error(key, placeholders)


def zone_bypass_service_failed_error(
    zone: ZoneState,
    reason: str,
    rolled_back_zones: Sequence[ZoneState],
    still_changed_zones: Sequence[ZoneState],
    *,
    bypass: bool,
) -> HomeAssistantError:
    """Return the translated error when zone bypass failed and was rolled back."""
    zone_label = zone_bypass_label(zone)
    still_numbers = zone_number_list(list(still_changed_zones))
    rolled_numbers = zone_number_list(list(rolled_back_zones))
    if still_changed_zones:
        still_ph_key = (
            "still_bypassed_zone_numbers" if bypass else "still_unbypassed_zone_numbers"
        )
        if rolled_back_zones:
            translation_key = (
                "zone_bypass_failed_still_bypassed"
                if bypass
                else "zone_bypass_failed_still_unbypassed"
            )
            return _translated_error(
                translation_key,
                {
                    "zone": zone_label,
                    "reason": reason,
                    "rolled_back_zone_numbers": rolled_numbers,
                    still_ph_key: still_numbers,
                },
            )
        translation_key = (
            "zone_bypass_failed_still_bypassed_no_restore"
            if bypass
            else "zone_bypass_failed_still_unbypassed_no_restore"
        )
        return _translated_error(
            translation_key,
            {"zone": zone_label, "reason": reason, still_ph_key: still_numbers},
        )
    return _translated_error(
        "zone_bypass_failed_rolled_back",
        {
            "zone": zone_label,
            "reason": reason,
            "rolled_back_zone_numbers": rolled_numbers,
        },
    )


def zone_bypass_unacknowledged_failed_error(
    zone: ZoneState,
    rolled_back_zones: Sequence[ZoneState],
    still_changed_zones: Sequence[ZoneState],
    *,
    bypass: bool,
) -> HomeAssistantError:
    """Return the translated error when an unacknowledged bypass failed mid-call."""
    zone_label = zone_bypass_label(zone)
    still_numbers = zone_number_list(list(still_changed_zones))
    rolled_numbers = zone_number_list(list(rolled_back_zones))
    if still_changed_zones:
        still_ph_key = (
            "still_bypassed_zone_numbers" if bypass else "still_unbypassed_zone_numbers"
        )
        if rolled_back_zones:
            translation_key = (
                "zone_bypass_failed_not_acknowledged_still_bypassed"
                if bypass
                else "zone_bypass_failed_not_acknowledged_still_unbypassed"
            )
            return _translated_error(
                translation_key,
                {
                    "zone": zone_label,
                    "rolled_back_zone_numbers": rolled_numbers,
                    still_ph_key: still_numbers,
                },
            )
        translation_key = (
            "zone_bypass_failed_not_acknowledged_still_bypassed_no_restore"
            if bypass
            else "zone_bypass_failed_not_acknowledged_still_unbypassed_no_restore"
        )
        return _translated_error(
            translation_key,
            {"zone": zone_label, still_ph_key: still_numbers},
        )
    return _translated_error(
        "zone_bypass_failed_not_acknowledged_rolled_back",
        {"zone": zone_label, "rolled_back_zone_numbers": rolled_numbers},
    )
