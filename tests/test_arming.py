# ruff: noqa: S101 -- asserts are the contract under test
"""Tests for Elke27 hub arming and disarming."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any
import unittest
from unittest.mock import MagicMock, create_autospec

import pytest

_HAS_DEPS = all(
    importlib.util.find_spec(name) is not None
    for name in ("homeassistant", "elke27_lib")
)

if _HAS_DEPS:
    sys.path.insert(0, str(Path(__file__).parents[1]))

    from elke27_lib import ArmMode
    from elke27_lib.client import Elke27Client
    from elke27_lib.errors import (
        Elke27AuthError,
        Elke27CodeRejectedError,
        Elke27LinkRequiredError,
        Elke27LinkSlotsFullError,
        Elke27PanelError,
        Elke27PinRequiredError,
    )

    from custom_components.elke27 import _service_mode_to_arm_mode
    from custom_components.elke27.arming import is_definitive_refusal
    from custom_components.elke27.errors import panel_error_code
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
    from tests.conftest import make_coordinator


def _hub_with_client(client: Any) -> Any:
    hub = make_coordinator(MagicMock())
    hub._client = client  # noqa: SLF001 -- the test installs the mock client on the coordinator
    return hub


def _client() -> Any:
    # Autospec enforces the real elke27 signatures (keyword-only mode/pin).
    return create_autospec(Elke27Client, instance=True)


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class HubArmingTest(unittest.IsolatedAsyncioTestCase):
    """Test that the hub calls the elke27 arm API with the right arguments."""

    async def test_arm_away_uses_library_api(self) -> None:
        """Arm away calls async_arm_area with keyword arguments."""
        client = _client()
        hub = _hub_with_client(client)
        assert await hub.async_arm_area(1, ArmMode.ARMED_AWAY, "1234")
        client.async_arm_area.assert_awaited_once_with(
            1,
            mode=ArmMode.ARMED_AWAY,
            pin="1234",
            auto_stay_cancel=False,
            exit_delay_cancel=False,
            return_result=True,
        )
        client.async_execute.assert_not_called()

    async def test_arm_home_maps_to_stay(self) -> None:
        """Arm home maps to the panel's stay mode."""
        client = _client()
        hub = _hub_with_client(client)
        await hub.async_arm_area(2, ArmMode.ARMED_STAY, "0042")
        client.async_arm_area.assert_awaited_once_with(
            2,
            mode=ArmMode.ARMED_STAY,
            pin="0042",
            auto_stay_cancel=False,
            exit_delay_cancel=False,
            return_result=True,
        )

    async def test_custom_bypass_arms_away(self) -> None:
        """Custom bypass arms away after the entity bypasses zones."""
        client = _client()
        hub = _hub_with_client(client)
        await hub.async_arm_area(1, "ARMED_CUSTOM_BYPASS", "1234")
        assert client.async_arm_area.await_args.kwargs["mode"] is ArmMode.ARMED_AWAY

    async def test_automatic_arming_flags_are_passed(self) -> None:
        """alarm_arm_automatic flags reach the library call."""
        client = _client()
        hub = _hub_with_client(client)
        for service_mode, expected in (
            ("away", ArmMode.ARMED_AWAY),
            ("home", ArmMode.ARMED_STAY),
        ):
            client.async_arm_area.reset_mock()
            await hub.async_arm_area(
                3,
                _service_mode_to_arm_mode(service_mode),
                "1234",
                auto_stay_cancel=True,
                exit_delay_cancel=True,
            )
            client.async_arm_area.assert_awaited_once_with(
                3,
                mode=expected,
                pin="1234",
                auto_stay_cancel=True,
                exit_delay_cancel=True,
                return_result=True,
            )

    async def test_arm_night_uses_library_api(self) -> None:
        """Arm night calls async_arm_area with ARMED_NIGHT."""
        client = _client()
        hub = _hub_with_client(client)
        assert await hub.async_arm_area(1, ArmMode.ARMED_NIGHT, "1234")
        client.async_arm_area.assert_awaited_once_with(
            1,
            mode=ArmMode.ARMED_NIGHT,
            pin="1234",
            auto_stay_cancel=False,
            exit_delay_cancel=False,
            return_result=True,
        )

    async def test_panel_rejection_reason_is_shown_and_logged(self) -> None:
        """A not-ready refusal is a translated user error; the code is logged."""
        client = _client()
        client.async_arm_area.side_effect = Elke27PanelError(
            11015, "area not ready (open or faulted zones)"
        )
        hub = _hub_with_client(client)
        with (
            self.assertLogs(
                "custom_components.elke27.coordinator", level="WARNING"
            ) as logs,
            pytest.raises(ServiceValidationError) as ctx,
        ):
            await hub.async_arm_area(1, ArmMode.ARMED_AWAY, "1234")
        assert ctx.value.translation_key == "not_ready"
        assert "panel error 11015" in logs.output[0]
        assert "1234" not in logs.output[0]

    async def test_disarm_rejection_without_panel_code_is_logged(self) -> None:
        """Errors without a panel code are still logged as warnings."""
        client = _client()
        client.async_disarm_area.side_effect = Elke27AuthError("Denied.")
        hub = _hub_with_client(client)
        with (
            self.assertLogs(
                "custom_components.elke27.coordinator", level="WARNING"
            ) as logs,
            pytest.raises(HomeAssistantError),
        ):
            await hub.async_disarm_area(1, "1234")
        assert "Area 1 disarm failed: Denied." in logs.output[0]

    async def test_unknown_mode_is_rejected(self) -> None:
        """An unknown arm mode is rejected before reaching the panel."""
        client = _client()
        hub = _hub_with_client(client)
        with pytest.raises(HomeAssistantError):
            await hub.async_arm_area(1, ArmMode.DISARMED, "1234")
        client.async_arm_area.assert_not_called()

    async def test_non_numeric_code_rejected(self) -> None:
        """Non-numeric codes are rejected before reaching the panel."""
        client = _client()
        hub = _hub_with_client(client)
        with pytest.raises(HomeAssistantError):
            await hub.async_arm_area(1, ArmMode.ARMED_AWAY, "12a4")
        client.async_arm_area.assert_not_called()

    async def test_missing_code_raises_pin_required(self) -> None:
        """A missing code raises the PIN-required error the entities expect."""
        hub = _hub_with_client(_client())
        with pytest.raises(Elke27PinRequiredError):
            await hub.async_arm_area(1, ArmMode.ARMED_AWAY, None)

    async def test_library_error_becomes_ha_error(self) -> None:
        """Library failures surface as HomeAssistantError, not a silent fallback."""
        client = _client()
        client.async_arm_area.side_effect = Elke27AuthError(
            "Authentication failed for this operation."
        )
        hub = _hub_with_client(client)
        with pytest.raises(HomeAssistantError) as ctx:
            await hub.async_arm_area(1, ArmMode.ARMED_AWAY, "1234")
        assert ctx.value.translation_key == "panel_error"
        client.async_execute.assert_not_called()

    async def test_disarm_uses_library_api(self) -> None:
        """Disarm calls async_disarm_area with keyword arguments."""
        client = _client()
        hub = _hub_with_client(client)
        assert await hub.async_disarm_area(1, "1234")
        client.async_disarm_area.assert_awaited_once_with(
            1,
            pin="1234",
            auto_stay_cancel=False,
            exit_delay_cancel=False,
            return_result=True,
        )
        client.async_execute.assert_not_called()

    async def test_no_client_returns_false(self) -> None:
        """Without a connected client the request is not sent."""
        hub = _hub_with_client(None)
        assert not await hub.async_arm_area(1, ArmMode.ARMED_AWAY, "1234")
        assert not await hub.async_disarm_area(1, "1234")


class _ForeignError(Exception):
    """An exception outside elke27 that happens to carry a panel_error_code."""

    panel_error_code = 11008


def _caused_by(err: BaseException, cause: BaseException) -> BaseException:
    err.__cause__ = cause
    return err


@pytest.mark.parametrize(
    ("err", "code"),
    [
        (Elke27PanelError(11008, "not authorized"), 11008),
        (Elke27CodeRejectedError(11037, "invalid PIN"), 11037),
        (Elke27LinkRequiredError(panel_error_code=11006), 11006),
        (Elke27LinkSlotsFullError(panel_error_code=11010), 11010),
        (Elke27LinkRequiredError(), None),
        (_ForeignError(), None),
    ],
    ids=["panel", "code rejected", "link required", "slots full", "no code", "foreign"],
)
def test_panel_error_code_reads_public_types(
    err: BaseException, code: int | None
) -> None:
    """Only the public elke27 errors that carry a panel code report one."""
    assert panel_error_code(err) == code


@pytest.mark.parametrize(
    ("err", "code"),
    [
        (
            _caused_by(HomeAssistantError("x"), Elke27PanelError(11015, "not ready")),
            11015,
        ),
        (
            _caused_by(
                HomeAssistantError("x"),
                _caused_by(ValueError("y"), Elke27PanelError(11015, "not ready")),
            ),
            11015,
        ),
        (
            _caused_by(Elke27LinkRequiredError(), Elke27PanelError(11008, "denied")),
            11008,
        ),
        (_caused_by(HomeAssistantError("x"), _ForeignError()), None),
    ],
    ids=["one level", "two levels", "codeless public error", "foreign cause"],
)
def test_panel_error_code_walks_the_cause_chain(
    err: BaseException, code: int | None
) -> None:
    """The code comes from the first public error in the cause chain that has one."""
    assert panel_error_code(err) == code


@pytest.mark.parametrize(
    ("err", "definitive"),
    [
        (_ForeignError(), False),
        (Elke27LinkRequiredError(), False),
        (Elke27LinkRequiredError(panel_error_code=11006), True),
        (Elke27LinkSlotsFullError(panel_error_code=11010), True),
        (
            _caused_by(
                HomeAssistantError("x"),
                Elke27LinkRequiredError(panel_error_code=11006),
            ),
            True,
        ),
        (_caused_by(HomeAssistantError("x"), _ForeignError()), False),
    ],
    ids=[
        "foreign",
        "link required without code",
        "link required with code",
        "slots full with code",
        "wrapped public error",
        "wrapped foreign",
    ],
)
def test_definitive_refusal_requires_a_public_code_type(
    err: BaseException, *, definitive: bool
) -> None:
    """A panel code counts as a definitive refusal only on a public elke27 error."""
    assert is_definitive_refusal(err) is definitive


if __name__ == "__main__":
    unittest.main()
