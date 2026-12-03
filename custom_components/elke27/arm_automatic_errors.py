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
    zone_display_label,
    zone_display_list,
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


def _count_suffix(*groups: Sequence[ZoneState]) -> str:
    """Return _one/_other (or combined) suffixes for list placeholders."""
    return "".join("_one" if len(group) == 1 else "_other" for group in groups)


def _arm_key(
    base: str,
    area: AreaPhrase,
    zone: ZonePhrase | None = None,
    *lists: Sequence[ZoneState],
) -> str:
    """Build a catalog key from area name presence and list lengths."""
    del zone
    key = f"{base}_{'named' if area.named else 'unnamed'}"
    if lists:
        key = f"{key}{_count_suffix(*lists)}"
    return key


def _area_placeholders(area: AreaPhrase) -> dict[str, str]:
    if area.named:
        return {"area_name": area.name, "area_number": area.number}
    return {"area_number": area.number}


def _zone_placeholders(zone: ZonePhrase) -> dict[str, str]:
    name = zone.name if zone.named else None
    return {"zone": zone_display_label(zone_id=int(zone.number), name=name)}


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
    cleared_zones = list(rolled_back_zones)
    still_zones = list(still_bypassed_zones)
    cleared = zone_display_list(cleared_zones)
    still = zone_display_list(still_zones)
    placeholders = _area_placeholders(area)

    if pin_required:
        if still:
            if cleared:
                key = _arm_key(
                    "arm_automatic_not_armed_pin_required_still_bypassed_partial_rollback",
                    area,
                    None,
                    cleared_zones,
                    still_zones,
                )
                ph = {
                    **placeholders,
                    "restored_zones": cleared,
                    "still_bypassed_zones": still,
                }
            else:
                key = _arm_key(
                    "arm_automatic_not_armed_pin_required_still_bypassed",
                    area,
                    None,
                    still_zones,
                )
                ph = {**placeholders, "still_bypassed_zones": still}
            return _translated_validation_error(key, ph)
        if cleared:
            key = _arm_key(
                "arm_automatic_not_armed_pin_required_rolled_back",
                area,
                None,
                cleared_zones,
            )
            return _translated_validation_error(
                key, {**placeholders, "restored_zones": cleared}
            )
        action: PinAction = "arm"
        return pin_required_error(action)

    if reason == ARM_NOT_SENT_REASON:
        if still and cleared:
            key = _arm_key(
                "arm_automatic_not_armed_disconnected_partial_rollback",
                area,
                None,
                cleared_zones,
                still_zones,
            )
            ph = {
                **placeholders,
                "restored_zones": cleared,
                "still_bypassed_zones": still,
            }
        elif still:
            key = _arm_key(
                "arm_automatic_not_armed_disconnected_still_bypassed",
                area,
                None,
                still_zones,
            )
            ph = {**placeholders, "still_bypassed_zones": still}
        elif cleared:
            key = _arm_key(
                "arm_automatic_not_armed_disconnected_rolled_back",
                area,
                None,
                cleared_zones,
            )
            ph = {**placeholders, "restored_zones": cleared}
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
                cleared_zones,
                still_zones,
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "restored_zones": cleared,
                "still_bypassed_zones": still,
            }
        elif still:
            key = _arm_key(
                "arm_automatic_not_armed_bypass_unconfirmed_still_bypassed",
                area,
                zone_phrase,
                still_zones,
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "still_bypassed_zones": still,
            }
        elif cleared:
            key = _arm_key(
                "arm_automatic_not_armed_bypass_unconfirmed_rolled_back",
                area,
                zone_phrase,
                cleared_zones,
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "restored_zones": cleared,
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
                "arm_automatic_not_armed_zone_partial_rollback",
                area,
                zone_phrase,
                cleared_zones,
                still_zones,
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "restored_zones": cleared,
                "still_bypassed_zones": still,
            }
        elif still:
            key = _arm_key(
                "arm_automatic_not_armed_zone_still_bypassed",
                area,
                zone_phrase,
                still_zones,
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "still_bypassed_zones": still,
            }
        elif cleared:
            key = _arm_key(
                "arm_automatic_not_armed_zone_rolled_back",
                area,
                zone_phrase,
                cleared_zones,
            )
            ph = {
                **placeholders,
                **_zone_placeholders(zone_phrase),
                "restored_zones": cleared,
            }
        else:
            key = _arm_key("arm_automatic_not_armed_zone", area, zone_phrase)
            ph = {**placeholders, **_zone_placeholders(zone_phrase)}
        return _translated_error(key, ph)

    if still and cleared:
        key = _arm_key(
            "arm_automatic_not_armed_refused_partial_rollback",
            area,
            None,
            cleared_zones,
            still_zones,
        )
        ph = {
            **placeholders,
            "restored_zones": cleared,
            "still_bypassed_zones": still,
        }
        return _translated_error(key, ph)
    if still:
        key = _arm_key(
            "arm_automatic_not_armed_refused_still_bypassed", area, None, still_zones
        )
        ph = {**placeholders, "still_bypassed_zones": still}
        return _translated_error(key, ph)
    if cleared:
        key = _arm_key(
            "arm_automatic_not_armed_refused_rolled_back", area, None, cleared_zones
        )
        ph = {**placeholders, "restored_zones": cleared}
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
        key = _arm_key(
            "arm_automatic_uncertain_with_bypasses", area, None, bypassed_zones
        )
        placeholders = {
            **placeholders,
            "still_bypassed_zones": zone_display_list(list(bypassed_zones)),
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
        "still_bypassed_zones": zone_display_list(list(bypassed_zones)),
    }
    if arm_sent:
        key = _arm_key("arm_automatic_cancelled_arm_sent", area, None, bypassed_zones)
        return _translated_error(key, placeholders)
    key = _arm_key("arm_automatic_cancelled_bypasses", area, None, bypassed_zones)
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


def arm_automatic_pin_required_issue(
    area_id: int,
    snapshot: PanelSnapshot | None,
    *,
    entity_name: str | None,
) -> tuple[str, dict[str, str]]:
    """Return the no-list pin-required issue key and placeholders."""
    area = area_automatic_phrase(area_id, snapshot, entity_name=entity_name)
    key = f"arm_automatic_not_armed_pin_required_{'named' if area.named else 'unnamed'}"
    return key, _area_placeholders(area)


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
    lists: list[Sequence[ZoneState]] = []
    placeholders = {
        "zone": zone_bypass_label(zone),
        "reason": reason,
        "unconfirmed_zones": zone_display_list(list(unconfirmed_zones)),
    }
    if rolled_back_zones:
        lists.append(rolled_back_zones)
        placeholders["restored_zones"] = zone_display_list(list(rolled_back_zones))
    if still_changed_zones:
        lists.append(still_changed_zones)
        still_ph_key = "still_bypassed_zones" if bypass else "no_longer_bypassed_zones"
        placeholders[still_ph_key] = zone_display_list(list(still_changed_zones))
    lists.append(unconfirmed_zones)
    key = _UNCONFIRMED_KEYS[
        (bool(rolled_back_zones), bool(still_changed_zones), bypass)
    ]
    return _translated_error(f"{key}{_count_suffix(*lists)}", placeholders)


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
    still_labels = zone_display_list(list(still_changed_zones))
    rolled_labels = zone_display_list(list(rolled_back_zones))
    if still_changed_zones:
        still_ph_key = "still_bypassed_zones" if bypass else "no_longer_bypassed_zones"
        if rolled_back_zones:
            translation_key = (
                "zone_bypass_failed_still_bypassed"
                if bypass
                else "zone_bypass_failed_still_unbypassed"
            )
            return _translated_error(
                f"{translation_key}"
                f"{_count_suffix(rolled_back_zones, still_changed_zones)}",
                {
                    "zone": zone_label,
                    "reason": reason,
                    "restored_zones": rolled_labels,
                    still_ph_key: still_labels,
                },
            )
        translation_key = (
            "zone_bypass_failed_still_bypassed_no_restore"
            if bypass
            else "zone_bypass_failed_still_unbypassed_no_restore"
        )
        return _translated_error(
            f"{translation_key}{_count_suffix(still_changed_zones)}",
            {"zone": zone_label, "reason": reason, still_ph_key: still_labels},
        )
    return _translated_error(
        f"zone_bypass_failed_rolled_back{_count_suffix(rolled_back_zones)}",
        {
            "zone": zone_label,
            "reason": reason,
            "restored_zones": rolled_labels,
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
    still_labels = zone_display_list(list(still_changed_zones))
    rolled_labels = zone_display_list(list(rolled_back_zones))
    if still_changed_zones:
        still_ph_key = "still_bypassed_zones" if bypass else "no_longer_bypassed_zones"
        if rolled_back_zones:
            translation_key = (
                "zone_bypass_failed_not_acknowledged_still_bypassed"
                if bypass
                else "zone_bypass_failed_not_acknowledged_still_unbypassed"
            )
            return _translated_error(
                f"{translation_key}"
                f"{_count_suffix(rolled_back_zones, still_changed_zones)}",
                {
                    "zone": zone_label,
                    "restored_zones": rolled_labels,
                    still_ph_key: still_labels,
                },
            )
        translation_key = (
            "zone_bypass_failed_not_acknowledged_still_bypassed_no_restore"
            if bypass
            else "zone_bypass_failed_not_acknowledged_still_unbypassed_no_restore"
        )
        return _translated_error(
            f"{translation_key}{_count_suffix(still_changed_zones)}",
            {"zone": zone_label, still_ph_key: still_labels},
        )
    return _translated_error(
        f"zone_bypass_failed_not_acknowledged_rolled_back{_count_suffix(rolled_back_zones)}",
        {"zone": zone_label, "restored_zones": rolled_labels},
    )
