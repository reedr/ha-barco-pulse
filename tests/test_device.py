"""The JSON-RPC client."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.barco_pulse import device as d
from custom_components.barco_pulse.device import (
    BarcoAsleep,
    BarcoAuthError,
    BarcoDevice,
    normalize_mac,
)

from .conftest import MAC


@pytest.mark.parametrize(
    "text",
    ["00.0d.0a.51.1b.08", "00:0D:0A:51:1B:08", "000d.0a51.1b08", "00-0d-0a-51-1b-08", MAC],
)
def test_normalize_mac(text: str) -> None:
    assert normalize_mac(text) == MAC


@pytest.mark.parametrize("text", ["", "00:0d:0a:51:1b", "zz:0d:0a:51:1b:08", "10.0.1.103"])
def test_bad_mac(text: str) -> None:
    with pytest.raises(ValueError):
        normalize_mac(text)


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0.01)


@pytest.mark.parametrize(("split", "reverse"), [(False, False), (True, False), (False, True)])
async def test_session(barco, split: bool, reverse: bool) -> None:
    barco.split, barco.reverse = split, reverse
    dev = BarcoDevice("127.0.0.1", MAC, "1234")
    seen: list[dict] = []
    dev.set_callback(seen.append)
    try:
        await dev.check_connection()
        await _settle()
        assert dev.online and dev.authenticated
        data = dev.data
        assert data[d.SYSTEM_MODEL] == "Balder CS"
        assert data[d.INLET_T] == 22.6
        assert data[d.OUTPUT_RES] == "5120x2160"
        assert data[d.INPUT_SIGNAL] == "5120x2160@60 Hz"
        assert data[d.INPUT_SIGNAL_INFO] == {
            "bits_per_component": 10,
            "color_space": "REC2020",
            "chroma_sampling": "4:2:2",
            "gamma_type": "SMPTE_ST2084",
            "frame_rate": 59.941,
        }
        assert data[d.SOURCE_LIST][0] == "HDMI"
        assert not dev.is_on

        # One notification carrying several properties updates them all.
        await barco.set_props(
            {
                "environment.temperature.inlet.value": 23.04,
                "environment.temperature.outlet.value": 30.0,
                "system.health": "Warning",
            }
        )
        await _settle()
        assert (dev.data[d.INLET_T], dev.data[d.OUTLET_T]) == (23.0, 30.0)
        assert dev.data[d.SYSTEM_HEALTH] == "Warning"

        await dev.async_turn_on()
        await _settle()
        assert dev.is_on and dev.data[d.LASER_ON]
        await dev.async_select_source("SDI")
        await _settle()
        assert dev.data[d.INPUT_SOURCE] == "SDI"
        assert seen
    finally:
        await dev.async_close()


async def test_bad_pin(barco) -> None:
    dev = BarcoDevice("127.0.0.1", MAC, "9999")
    with pytest.raises(BarcoAuthError):
        await dev.async_test_connection()
    # At runtime a bad PIN still allows monitoring.
    await dev.check_connection()
    assert dev.online and not dev.authenticated
    await dev.async_close()


async def test_asleep(barco) -> None:
    barco.props["system.state"] = "eco"
    dev = BarcoDevice("127.0.0.1", MAC, None)
    with pytest.raises(BarcoAsleep):
        await dev.check_connection()
    assert dev.sleeping and not dev.online
    await dev.async_close()


async def test_goes_to_sleep_and_reconnects(barco) -> None:
    dev = BarcoDevice("127.0.0.1", MAC, None)
    await dev.check_connection()
    await _settle()
    await barco.sleep()
    await _settle()
    assert not dev.online and dev.sleeping
    # Live readings are cleared; identity and source list are kept.
    assert d.INLET_T not in dev.data and dev.data[d.SYSTEM_MODEL] == "Balder CS"
    await barco.wake()
    await dev.async_poll()
    assert dev.online and not dev.sleeping
    await dev.async_close()


async def test_dropped_connection_reconnects(barco) -> None:
    dev = BarcoDevice("127.0.0.1", MAC, None)
    await dev.check_connection()
    await _settle()
    for writer, _ in barco._clients:
        writer.close()
    for _ in range(100):
        await asyncio.sleep(0.02)
        if dev.online and len(barco._clients) == 1:
            break
    assert dev.online
    await dev.async_close()


async def test_power_on_waits_for_wake_to_settle(barco, wol) -> None:
    """10/18: the woken projector came back in standby heading for ready and refused
    the queued power-on ("busy transitioning"). It must be sent once it settles."""
    dev = BarcoDevice("127.0.0.1", MAC, "1234")
    await dev.check_connection()
    await _settle()
    await barco.sleep()
    await _settle()
    assert dev.sleeping

    real_wake = barco.wake

    async def wake_slowly(state: str = "ready", settle_after: float | None = None) -> None:
        await real_wake("ready", settle_after=0.4)

    barco.wake = wake_slowly
    try:
        await dev.async_turn_on()
        for _ in range(150):
            await asyncio.sleep(0.02)
            if dev.is_on:
                break
        assert dev.is_on
        assert barco.methods().count("system.poweron") == 1
    finally:
        await dev.async_close()


async def test_busy_refusal_is_retried(barco) -> None:
    dev = BarcoDevice("127.0.0.1", MAC, "1234")
    await dev.check_connection()
    await _settle()
    barco.busy_once = True
    try:
        await dev.async_turn_on()
        await _settle()
        # Refused once; re-sent at the next state report.
        assert not dev.is_on
        await barco.set_props({"system.state": "ready"})
        await _settle()
        assert dev.is_on
        assert barco.methods().count("system.poweron") == 2
    finally:
        await dev.async_close()


async def test_power_on_while_transitioning_is_queued(barco) -> None:
    dev = BarcoDevice("127.0.0.1", MAC, "1234")
    await dev.check_connection()
    await _settle()
    await barco.set_props({"system.state": "deconditioning", "system.targetstate": "ready"})
    await _settle()
    try:
        await dev.async_turn_on()
        await _settle()
        assert "system.poweron" not in barco.methods()
        await barco.set_props({"system.state": "ready"})
        await _settle()
        assert dev.is_on and barco.methods().count("system.poweron") == 1
    finally:
        await dev.async_close()


NOT_IN_STANDBY = {
    "system.health",
    "illumination.state",
    "image.window.main.source",
    "image.connector.hdmi.detectedsignal",
    "image.resolution.processing.size",
    "environment.temperature.outlet.value",
    "environment.temperature.mainboard.value",
    "image.source.list",
}
NEVER = {"environment.temperature.inlet.value", "illumination.sources.laser.status"}


async def test_missing_properties(barco) -> None:
    """12/30: a Heimdall+ lacks some properties, and most of the others in standby."""
    barco.gone = NOT_IN_STANDBY | NEVER
    barco.props |= {"system.state": "standby", "system.targetstate": "standby"}
    dev = BarcoDevice("127.0.0.1", MAC, "1234")
    try:
        await dev.check_connection()
        await _settle()
        assert dev.online and dev.authenticated
        assert dev.data[d.SYSTEM_STATE] == "standby"
        assert d.SYSTEM_HEALTH in dev.missing and d.INLET_T not in dev.data

        # They turn up shortly after the state change: found by a later poll.
        await barco.set_props({"system.state": "ready", "system.targetstate": "ready"})
        await _settle()
        assert d.SYSTEM_HEALTH not in dev.data
        barco.gone = set(NEVER)
        await dev.async_poll()
        await _settle()
        assert set(dev.missing) == NEVER | {d.DMD_T, *d.ALIASES}
        assert dev.data[d.OUTLET_T] == 28.1 and dev.data[d.SOURCE_LIST][0] == "HDMI"
        # And they are subscribed to, not just read.
        await barco.set_props({"environment.temperature.outlet.value": 31.0})
        await _settle()
        assert dev.data[d.OUTLET_T] == 31.0

        await dev.async_turn_on()
        await _settle()
        assert dev.is_on

        # Back in standby the readings go, rather than stay at their last value.
        barco.gone = NOT_IN_STANDBY | NEVER
        await barco.set_props({"system.state": "standby", "system.targetstate": "standby"})
        await _settle()
        assert d.OUTLET_T not in dev.data and d.INPUT_SIGNAL not in dev.data
        assert dev.online
    finally:
        await dev.async_close()


async def test_aliased_temperatures(barco) -> None:
    """A Heimdall+ has the inlet temperature under another name."""
    barco.gone = {d.INLET_T, d.MAINBOARD_T, d.OUTLET_T}
    alias = "environment.fanmotorcontrolboard.inlettemperature.value"
    barco.props |= {alias: 21.4, d.DMD_T: 50.8125}
    dev = BarcoDevice("127.0.0.1", MAC, "1234")
    try:
        await dev.check_connection()
        await _settle()
        assert (dev.data[d.INLET_T], dev.data[d.DMD_T]) == (21.4, 50.8)
        assert d.OUTLET_T not in dev.data
        # Rechecking the usual name doesn't clear it; losing the alias does.
        await dev.async_poll()
        await _settle()
        assert dev.data[d.INLET_T] == 21.4
        barco.gone.add(alias)
        await barco.set_props({"system.state": "standby"})
        await _settle()
        assert d.INLET_T not in dev.data
    finally:
        await dev.async_close()


async def test_rechecks_end(barco) -> None:
    barco.gone = set(NEVER)
    dev = BarcoDevice("127.0.0.1", MAC, "1234")
    try:
        await dev.check_connection()
        for _ in range(6):
            await dev.async_poll()
            await _settle()
        count = len(barco.requests)
        await dev.async_poll()
        await _settle()
        assert len(barco.requests) == count + 1
    finally:
        await dev.async_close()


async def test_describe(barco) -> None:
    barco.gone = set(NEVER)
    dev = BarcoDevice("127.0.0.1", MAC, "1234")
    found = await dev.async_describe()
    assert "error" not in found
    assert found["properties"]["environment.temperature.outlet.value"] == 28.1
    assert not NEVER & set(found["properties"])


async def test_pin_not_logged(barco, caplog) -> None:
    caplog.set_level("DEBUG")
    dev = BarcoDevice("127.0.0.1", MAC, "1234")
    await dev.check_connection()
    await _settle()
    await dev.async_close()
    assert "authenticate" in caplog.text and "1234" not in caplog.text
