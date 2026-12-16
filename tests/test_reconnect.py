# ruff: noqa: S101 -- asserts are the contract under test
"""Direct tests for ReconnectSupervisor (ADR-0125 D2)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, call, patch

from elke27_lib.errors import (
    Elke27AuthError,
    Elke27ConnectionError,
    Elke27ProtocolError,
)
import pytest

from custom_components.elke27.const import DOMAIN, ISSUE_RECONNECT_FAILED
from custom_components.elke27.reconnect import ReconnectSupervisor

if TYPE_CHECKING:
    from collections.abc import Iterator

    from homeassistant.core import HomeAssistant

MODULE = "custom_components.elke27.reconnect"
ISSUE_ID = f"{ISSUE_RECONNECT_FAILED}_entry1"
TRANSPORT_FAILURE_STREAK = 10
AUTH_REFUSAL_RUNS = 2


class _Harness:
    """
    A supervisor with a fake connect and a fake client that must stay idle.

    Any call on the fake client would be a command replay.
    """

    def __init__(self, hass: HomeAssistant, errors: list[BaseException | None]) -> None:
        self.errors = list(errors)
        self.stopping = False
        self.client = MagicMock()
        self.connect = AsyncMock(side_effect=self._connect)
        self.on_reconnected = MagicMock()
        self.entry = MagicMock()
        self.entry.entry_id = "entry1"
        self.entry.title = "Panel"
        bg_task = self.entry.async_create_background_task
        bg_task.side_effect = lambda hass_, coro, name: (
            hass_.async_create_background_task(coro, name)
        )
        self.supervisor = ReconnectSupervisor(
            hass,
            self.entry,
            connect=self.connect,
            is_stopping=lambda: self.stopping,
            on_reconnected=self.on_reconnected,
        )

    async def _connect(self) -> None:
        """Raise the next scripted error; the last one also stops the loop."""
        err = self.errors.pop(0) if self.errors else None
        if not self.errors and err is not None:
            self.stopping = True
        if err is not None:
            raise err


async def _run(h: _Harness) -> None:
    """Start the loop through the public API and wait for it to end."""
    h.supervisor.start()
    task = h.supervisor.task
    assert task is not None
    await task


@pytest.fixture
def ir_mock() -> Iterator[MagicMock]:
    """Patch the issue registry helpers used by the supervisor."""
    manager = MagicMock()
    with (
        patch(f"{MODULE}.ir.async_create_issue", manager.create),
        patch(f"{MODULE}.ir.async_delete_issue", manager.delete),
        patch(f"{MODULE}.asyncio.sleep", AsyncMock()) as sleep_mock,
        patch(f"{MODULE}.random.uniform", return_value=1.0),
    ):
        manager.sleep = sleep_mock
        yield manager


async def test_start_twice_creates_one_task(hass: HomeAssistant) -> None:
    """start() is single-flight while a task is running."""
    h = _Harness(hass, [])
    gate = asyncio.Event()

    async def _blocked() -> None:
        await gate.wait()

    h.connect.side_effect = _blocked
    h.supervisor.start()
    first = h.supervisor.task
    h.supervisor.start()
    assert h.supervisor.task is first
    assert h.entry.async_create_background_task.call_count == 1
    gate.set()
    await hass.async_block_till_done()
    assert first is not None
    assert first.done()


async def test_start_while_stopping_does_nothing(hass: HomeAssistant) -> None:
    """start() is a no-op once the hub is stopping."""
    h = _Harness(hass, [])
    h.stopping = True
    h.supervisor.start()
    assert h.supervisor.task is None
    h.entry.async_create_background_task.assert_not_called()


async def test_backoff_bounds_and_cap(hass: HomeAssistant, ir_mock: MagicMock) -> None:
    """Base delay is min(60, 2**n), jitter scales it, the cap is 60 * 1.2 (#79)."""
    h = _Harness(hass, [])
    failures = [Elke27ConnectionError("down")] * TRANSPORT_FAILURE_STREAK
    h.connect.side_effect = [*failures, None]
    with patch(f"{MODULE}.random.uniform", return_value=1.2) as uniform:
        await _run(h)
    uniform.assert_called_with(0.8, 1.2)
    delays = [c.args[0] for c in ir_mock.sleep.await_args_list]
    expected = [min(60, 2**n) * 1.2 for n in range(1, TRANSPORT_FAILURE_STREAK + 1)]
    assert delays == pytest.approx(expected)
    assert max(delays) == pytest.approx(60 * 1.2)
    assert h.supervisor.attempts == 0


@pytest.mark.parametrize("jitter", [0.8, 1.2])
async def test_long_outage_stays_at_cap(
    hass: HomeAssistant, ir_mock: MagicMock, jitter: float
) -> None:
    """A ~20 min outage stays at the cap: 48-72 s per retry, never rising (#79)."""
    h = _Harness(hass, [Elke27ConnectionError("down")] * 20)
    with patch(f"{MODULE}.random.uniform", return_value=jitter):
        await _run(h)
    delays = [c.args[0] for c in ir_mock.sleep.await_args_list]
    assert delays == pytest.approx([min(60, 2**n) * jitter for n in range(1, 21)])
    assert delays[-15:] == pytest.approx([60 * jitter] * 15)


async def test_next_outage_restarts_at_base_delay(
    hass: HomeAssistant, ir_mock: MagicMock
) -> None:
    """After a successful reconnect, the next outage starts again at 2 s (#79)."""
    h = _Harness(hass, [Elke27ConnectionError("down")] * 3 + [None])
    await _run(h)
    assert [c.args[0] for c in ir_mock.sleep.await_args_list] == [2, 4, 8]
    ir_mock.sleep.reset_mock()
    h.errors = [Elke27ConnectionError("down"), None]
    h.stopping = False
    await _run(h)
    assert [c.args[0] for c in ir_mock.sleep.await_args_list] == [2]


async def test_non_transport_issue_on_third_failure(
    hass: HomeAssistant, ir_mock: MagicMock
) -> None:
    """Two non-transport failures raise no issue; the third does."""
    h = _Harness(hass, [Elke27ProtocolError("a"), Elke27ProtocolError("b")])
    await _run(h)
    ir_mock.create.assert_not_called()
    assert not h.supervisor.issue_active

    h = _Harness(hass, [Elke27ProtocolError("a")] * 3)
    await _run(h)
    assert ir_mock.create.call_count == 1
    assert ir_mock.create.call_args.args[1:3] == (DOMAIN, ISSUE_ID)
    assert h.supervisor.issue_active


async def test_transport_failures_never_raise_issue(
    hass: HomeAssistant, ir_mock: MagicMock
) -> None:
    """Ten transport failures in a row raise no Repairs issue."""
    h = _Harness(hass, [Elke27ConnectionError("down")] * TRANSPORT_FAILURE_STREAK)
    await _run(h)
    ir_mock.create.assert_not_called()
    assert h.supervisor.attempts == TRANSPORT_FAILURE_STREAK


async def test_transport_failure_does_not_reset_streak(
    hass: HomeAssistant, ir_mock: MagicMock
) -> None:
    """A transport failure between non-transport failures keeps the streak."""
    h = _Harness(
        hass,
        [
            Elke27ProtocolError("1"),
            Elke27ProtocolError("2"),
            Elke27ConnectionError("down"),
            Elke27ProtocolError("3"),
        ],
    )
    await _run(h)
    assert ir_mock.create.call_count == 1


async def test_auth_deletes_issue_before_reauth_once(
    hass: HomeAssistant, ir_mock: MagicMock
) -> None:
    """Auth refusal deletes the issue first, then starts reauth exactly once."""
    h = _Harness(hass, [])
    h.entry.async_start_reauth = ir_mock.reauth
    h.connect.side_effect = Elke27AuthError("bad")
    for _ in range(AUTH_REFUSAL_RUNS):
        await _run(h)
    ordered = [c for c in ir_mock.mock_calls if c[0] in ("delete", "reauth")]
    assert ordered[:2] == [call.delete(hass, DOMAIN, ISSUE_ID), call.reauth(hass)]
    assert ir_mock.reauth.call_count == 1
    assert h.supervisor.reauth_requested
    assert h.supervisor.attempts == 0
    assert h.connect.await_count == AUTH_REFUSAL_RUNS


async def test_success_clears_issue_and_notifies_once(
    hass: HomeAssistant, ir_mock: MagicMock
) -> None:
    """Success clears the issue, resets attempts and notifies exactly once."""
    h = _Harness(hass, [])
    h.connect.side_effect = [Elke27ProtocolError("x")] * 3 + [None]
    await _run(h)
    assert ir_mock.create.call_count == 1
    ir_mock.delete.assert_called_with(hass, DOMAIN, ISSUE_ID)
    assert not h.supervisor.issue_active
    assert h.supervisor.attempts == 0
    h.on_reconnected.assert_called_once_with()


async def test_cancel_mid_sleep(hass: HomeAssistant) -> None:
    """cancel() during the backoff sleep cancels the task and resets attempts."""
    h = _Harness(hass, [])
    h.connect.side_effect = Elke27ConnectionError("down")
    with patch(f"{MODULE}.random.uniform", return_value=1.0):
        h.supervisor.start()
        task = h.supervisor.task
        assert task is not None
        for _ in range(5):
            await asyncio.sleep(0)
        assert h.supervisor.attempts == 1
        h.supervisor.cancel()
        await asyncio.wait([task])
    assert task.cancelled()
    assert h.supervisor.task is None
    assert h.supervisor.attempts == 0


async def test_async_stop_leaves_no_pending_task(hass: HomeAssistant) -> None:
    """The unload path awaits the cancelled task so nothing is left pending."""
    h = _Harness(hass, [])
    h.connect.side_effect = Elke27ConnectionError("down")
    with patch(f"{MODULE}.random.uniform", return_value=1.0):
        h.supervisor.start()
        task = h.supervisor.task
        for _ in range(5):
            await asyncio.sleep(0)
        await h.supervisor.async_stop()
    assert task is not None
    assert task.done()
    assert h.supervisor.task is None


@pytest.mark.usefixtures("ir_mock")
async def test_connect_is_the_only_side_effect(hass: HomeAssistant) -> None:
    """The supervisor never sends commands: it only calls connect (invariant 1)."""
    h = _Harness(hass, [])
    outcomes = [
        Elke27ConnectionError("down"),
        Elke27ProtocolError("p"),
        None,
    ]
    h.connect.side_effect = outcomes
    await _run(h)
    assert h.connect.await_count == len(outcomes)
    assert h.client.mock_calls == []
