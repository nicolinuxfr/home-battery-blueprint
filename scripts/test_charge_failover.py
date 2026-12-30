#!/usr/bin/env python3
"""Render the generated blueprint against isolated synthetic HA states.

Run in an environment containing Home Assistant and PyYAML:
    python scripts/test_charge_failover.py dist/en/home_battery_manager.yaml

No integration, service call, or actual Home Assistant instance is used.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile

import yaml
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.script_variables import ScriptVariables
from homeassistant.helpers.template import Template


class BlueprintLoader(yaml.SafeLoader):
    pass


BlueprintLoader.add_constructor("!input", lambda loader, node: ("input", loader.construct_scalar(node)))


def defaults(inputs):
    result = {}
    for key, definition in inputs.items():
        if "input" in definition:
            result.update(defaults(definition["input"]))
        elif "default" in definition:
            result[key] = definition["default"]
    return result


async def run_tests(source):
    blueprint = yaml.load(source, Loader=BlueprintLoader)
    now = datetime.now(timezone.utc)

    def simulate(slots, grid=-445, off_peak=False):
        hass = HomeAssistant(tempfile.gettempdir())
        inputs = defaults(blueprint["blueprint"]["input"])
        inputs.update(house_power_sensor="sensor.grid", off_peak_entities=["binary_sensor.off_peak"])

        def state(entity, value, age=0, updated_age=None):
            # Directly populate the state machine of this isolated instance:
            # no service calls or state changes are made on a real HA server.
            updated = now - timedelta(seconds=age if updated_age is None else updated_age)
            hass.states._states_data[entity] = State(
                entity, str(value),
                last_changed=updated,
                last_updated=updated,
                last_reported=now - timedelta(seconds=age),
            )

        state("sensor.grid", grid)
        state("binary_sensor.off_peak", "on" if off_peak else "off", age=60)

        for i, spec in slots.items():
            prefix = f"battery_{i}_"
            soc = f"sensor.soc_{i}"
            actual = f"sensor.power_{i}"
            target = f"number.target_{i}"
            availability = f"binary_sensor.online_{i}"
            inputs.update({
                prefix + "soc_sensor": soc,
                prefix + "target_power_entity": target,
                prefix + "actual_power_sensor": actual if spec.get("feedback", True) else "",
                prefix + "availability_sensor": availability if "online" in spec else "",
                prefix + "max_charge_w": spec.get("max_charge", 1200),
                prefix + "max_discharge_w": spec.get("max_discharge", 1200),
                prefix + "cooldown_seconds": spec.get("cooldown", 5),
                prefix + "connected_to_solar_panels": spec.get("solar", False),
                prefix + "charge_actions": [{"action": "test.charge"}],
                prefix + "discharge_actions": [{"action": "test.discharge"}],
            })
            state(soc, spec.get("soc", 37), age=spec.get("soc_age", 0))
            state(actual, spec.get("actual", 0), age=spec.get("power_age", 0),
                  updated_age=spec.get("power_updated_age"))
            state(target, spec.get("target", 0), age=spec.get("target_age", 60))
            if "online" in spec:
                state(availability, spec["online"])

        variables = {}
        for key, value in blueprint["variables"].items():
            if isinstance(value, tuple) and value[0] == "input":
                variables[key] = inputs[value[1]]
            elif isinstance(value, str) and ("{{" in value or "{%" in value):
                variables[key] = Template(value, hass)
            else:
                variables[key] = value

        return ScriptVariables(variables).async_render(
            hass, {"run_started_ts": now.timestamp()}
        )

    def targets(result, expected):
        assert result["charge_targets"] == {str(i): expected.get(i, 0) for i in range(1, 5)}, (
            result["operating_mode"], result["charge_targets"], expected
        )

    stale = dict(soc=37, actual=1199, soc_age=6000, power_age=6000, target=-445, target_age=1)
    healthy = dict(soc=37, actual=0)

    # Replays the December 29 failure: an old 1199 W discharge measurement,
    # frozen SoC, and a negative command that is accepted but not executed.
    result = simulate({3: stale, 4: healthy})
    targets(result, {4: 445})
    assert result["slot_3_charge_fallback"] is True
    assert result["signed_target_3"] == 0
    assert result["should_write_target_power_3"] is True
    assert result["managed_battery_power_w"] == 0
    assert not result["batteries"][0]["charge_locked"]

    # With a healthy battery already absorbing 100 W, keep that charge and
    # only add the raw 445 W export, not the stale 445 W command again.
    result = simulate({3: stale, 4: dict(healthy, actual=-100, target=-100)})
    targets(result, {4: 545})

    # During recovery the preferred charger should hold the compensated
    # value when net grid power settles near zero.
    result = simulate({3: dict(stale, target=0), 4: dict(healthy, actual=-545, target=-545)}, grid=0)
    targets(result, {4: 545})

    # The slot identifier must not matter: rotate roles through all four slots.
    for failed, working in ((1, 2), (2, 3), (4, 1)):
        result = simulate({failed: stale, working: healthy})
        targets(result, {working: 445})
        assert result[f"slot_{failed}_charge_fallback"]
        assert result[f"signed_target_{failed}"] == 0

    # Keep a stale charger as a last resort if a preferred one saturates.
    result = simulate({3: stale, 4: dict(healthy, max_charge=200)})
    targets(result, {3: 245, 4: 200})

    # All-idle / all-stale or intentionally open-loop operation must not
    # deadlock. A slot without an actual power sensor can still start.
    result = simulate({3: dict(stale, target=0)})
    targets(result, {3: 445})
    assert not result["slot_3_charge_fallback"]
    result = simulate({3: {"feedback": False, "soc": 20}, 4: healthy})
    targets(result, {3: 445})

    # A report with the same power value refreshes last_reported even if
    # last_updated remains old; that is not evidence of disconnection.
    result = simulate({3: dict(stale, soc=20, target=0, power_age=0, power_updated_age=6000),
                       4: healthy})
    targets(result, {3: 445})
    assert not result["slot_3_charge_feedback_degraded"]

    # Explicit offline, unavailable, and unknown states take precedence in
    # either direction. Some integrations leave the numeric target writable.
    for offline in ("off", "unavailable", "unknown"):
        for grid, target in ((-445, -445), (445, 445)):
            result = simulate({3: dict(stale, online=offline, target=target), 4: healthy}, grid=grid)
            assert result["slot_3_control_available"] is False
            assert result["signed_target_3"] == 0
            assert result["should_write_target_power_3"] is True
            assert result["should_run_charge_actions_3"] in (False, "false")
            assert result["should_run_discharge_actions_3"] in (False, "false")
            if grid < 0:
                targets(result, {4: 445})
            else:
                assert result["discharge_targets"]["3"] == 0
                assert result["discharge_targets"]["4"] > 0

    # Connection recovery while idle restores the original priority, and
    # invalid SoC or target values never reserve charge on a missing device.
    result = simulate({3: dict(healthy, soc=20, online="on"), 4: healthy})
    targets(result, {3: 445})
    for invalid in ({"soc": "unavailable"}, {"target": "unavailable"}):
        result = simulate({3: dict(stale, **invalid), 4: healthy})
        targets(result, {4: 445})
        assert not result["slot_3_control_available"]

    # An explicit connected sensor overrides the stale heuristic, so slow or
    # infrequently changing telemetry cannot deprioritize that charger.
    result = simulate({3: dict(stale, online="on", soc=20, target=0), 4: healthy})
    targets(result, {3: 445})
    assert not result["slot_3_charge_feedback_degraded"]

    # A full solar battery must not turn a failed charge command into a
    # fictional existing load to be added to the raw export.
    result = simulate({2: {"soc": 100, "solar": True, "actual": 445, "max_charge": 0},
                       3: stale, 4: healthy})
    targets(result, {4: 445})
    assert result["full_solar_existing_charge_w"] == 0

    result = simulate({3: stale, 4: healthy}, off_peak=True)
    assert result["operating_mode"] == "off_peak_pause"
    # The existing first action returns before the normal command path.
    assert "off_peak_active" in str(blueprint["actions"][0])
    print("Charge failover regression scenarios passed.")


if __name__ == "__main__":
    if "BLUEPRINT_SOURCE" in globals():
        source = BLUEPRINT_SOURCE
    else:
        source = Path(sys.argv[1] if len(sys.argv) > 1 else "dist/en/home_battery_manager.yaml").read_text()
    asyncio.run(run_tests(source))
