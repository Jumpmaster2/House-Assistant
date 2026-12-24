"""Visit of the house: switch, start and end, the heating of the areas and the panel."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.house_assistant.const import DOMAIN, EVENT_LOGBOOK
from custom_components.house_assistant.heating.const import DEFAULTS as HEATING_DEFAULTS
from custom_components.house_assistant.heating.logic.ai_schema import default_limits
from custom_components.house_assistant.heating.logic.controller import AreaStatus

SWITCH = "switch.house_assistant_visit"
START = "datetime.house_assistant_visit_start"
END = "datetime.house_assistant_visit_end"
ACTIVE = "binary_sensor.house_assistant_visit_active"
VACATION = "switch.house_assistant_vacation"
DAY = "2026-11-16 10:00:00+01:00"
NIGHT = "2026-11-16 22:00:00+01:00"


def _room(sub_id: str, name: str, **data: Any) -> ConfigSubentryData:
    return ConfigSubentryData(
        data={
            "name": name,
            "temperature_sensor": f"sensor.{sub_id}_temperature",
            "heater_switch": f"input_boolean.{sub_id}_circuit",
            **data,
        },
        subentry_id=sub_id,
        subentry_type="room",
        title=name,
        unique_id=None,
    )


def _window(room: str) -> ConfigSubentryData:
    return ConfigSubentryData(
        data={
            "name": room + " window",
            "room": room,
            "size": "medium",
            "wall": "front",
            "window_sensors": [f"binary_sensor.{room}_window"],
        },
        subentry_id=room + "_window",
        subentry_type="window",
        title=room + " window",
        unique_id=None,
    )


def _entry(
    living: dict[str, Any] | None = None,
    kids: dict[str, Any] | None = None,
    windows: tuple[str, ...] = (),
):
    return MockConfigEntry(
        domain=DOMAIN,
        title="House Assistant",
        data={"api_key": ""},
        options={
            "core": {"modules": ["heating"], "outdoor_temperature": "sensor.outdoor"},
            "heating": {**HEATING_DEFAULTS, "limits": default_limits()},
        },
        subentries_data=[
            _room("living", "Living room", visit_role="warm_floor", **(living or {})),
            _room("kids", "Kids room", visit_role="reduce", **(kids or {})),
            _room("bath", "Bath"),
            *[_window(room) for room in windows],
        ],
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry, temp: float = 20.0) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    hass.states.async_set("sensor.outdoor", "5", {"unit_of_measurement": "°C"})
    for room in ("living", "kids", "bath"):
        hass.states.async_set(f"input_boolean.{room}_circuit", "off")
        hass.states.async_set(
            f"sensor.{room}_temperature", str(temp), {"unit_of_measurement": "°C"}
        )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _switch(hass: HomeAssistant, entity_id: str, on: bool) -> None:
    await hass.services.async_call(
        "switch", "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def _advance(hass: HomeAssistant, freezer, delta: timedelta) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _coordinator(entry: MockConfigEntry) -> Any:
    return entry.runtime_data.modules["heating"].coordinator


async def test_switch_targets_logbook_and_restart(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    logbook = async_capture_events(hass, EVENT_LOGBOOK)
    entry = _entry()
    await _setup(hass, entry)
    coordinator = _coordinator(entry)
    assert hass.states.get(ACTIVE).state == "off"

    await _switch(hass, SWITCH, True)
    assert hass.states.get(ACTIVE).state == "on"
    assert any(e.data["message"] == "Visit starts." for e in logbook)
    await coordinator.async_refresh()
    areas = coordinator.areas
    assert coordinator.visit
    assert areas["living"].effective_target == 21.5
    assert areas["kids"].effective_target == 20.5
    assert areas["bath"].effective_target == 21.0  # no role: unchanged
    climate = hass.states.get("climate.living_room")
    assert climate.attributes["visit_active"] is True
    assert climate.attributes["visit_role"] == "warm_floor"

    # kept across a restart
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SWITCH).state == "on"

    await _switch(hass, SWITCH, False)
    assert any(e.data["message"] == "Visit ends." for e in logbook)
    coordinator = _coordinator(entry)
    await coordinator.async_refresh()
    assert coordinator.areas["living"].effective_target == 21.0
    assert coordinator.areas["kids"].effective_target == 21.0


async def test_targets_stay_within_the_limits(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    entry = _entry(living={"max_target": 21.2}, kids={"min_target": 20.8})
    await _setup(hass, entry)
    await _switch(hass, SWITCH, True)
    coordinator = _coordinator(entry)
    await coordinator.async_refresh()
    assert coordinator.areas["living"].effective_target == 21.2
    assert coordinator.areas["kids"].effective_target == 20.8


async def test_vacation_wins(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    entry = _entry()
    await _setup(hass, entry)
    await _switch(hass, SWITCH, True)
    await _switch(hass, VACATION, True)
    coordinator = _coordinator(entry)
    await coordinator.async_refresh()
    assert not coordinator.visit
    assert not coordinator.areas["living"].visit
    vacation = HEATING_DEFAULTS["vacation_temperature"]
    assert coordinator.areas["living"].effective_target == vacation
    assert coordinator.areas["kids"].effective_target == vacation


async def test_floor_pulses_by_day_not_at_night(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    entry = _entry()
    await _setup(hass, entry, temp=21.8)  # above the visit target: no thermostat demand
    await _switch(hass, SWITCH, True)
    coordinator = _coordinator(entry)
    living = coordinator.areas["living"]
    await coordinator.async_refresh()
    assert living.status == AreaStatus.VISIT_WARMUP
    freezer.tick(timedelta(minutes=60))
    await coordinator.async_refresh()
    assert living.runtime.visit_warmup_done
    # During the second visit hour: 30 min on, 30 min off.
    hass.states.async_set("input_boolean.living_circuit", "off", force_update=True)
    freezer.tick(timedelta(minutes=31))
    hass.states.async_set("sensor.living_temperature", "21.8", {"unit_of_measurement": "°C"})
    await coordinator._tick_area(living, dt_util.utcnow().timestamp(), 1, False, None)
    # a pulse also on a day without heating
    assert living.status == AreaStatus.VISIT_FLOOR
    assert living.decision.want_on
    assert living.visit_pulses
    # the room without a visit role stays off on a day without heating
    bath = coordinator.areas["bath"]
    await coordinator._tick_area(bath, dt_util.utcnow().timestamp(), 1, False, None)
    assert bath.status == AreaStatus.NO_HEATING_DAY

    freezer.move_to(NIGHT)
    await coordinator._tick_area(living, dt_util.utcnow().timestamp(), 1, True, None)
    assert living.status == AreaStatus.VISIT
    assert not living.decision.want_on
    assert living.effective_target == 21.5  # the raised target stays at night


async def test_start_end_and_warming_ahead(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    logbook = async_capture_events(hass, EVENT_LOGBOOK)
    entry = _entry()
    await _setup(hass, entry)
    coordinator = _coordinator(entry)
    now = dt_util.utcnow()
    start, end = now + timedelta(hours=3), now + timedelta(hours=8)
    for entity_id, value in ((END, end), (START, start)):
        await hass.services.async_call(
            "datetime", "set_value", {"entity_id": entity_id, "datetime": value}, blocking=True
        )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SWITCH).state == "off"
    await coordinator.async_refresh()
    living, kids = coordinator.areas["living"], coordinator.areas["kids"]
    assert not living.visit
    # dead time and preheat reserve (30 + 30 min by default) ahead of the start
    lead = max(3600, living.learned_values.dead_time_s + HEATING_DEFAULTS["preheat_reserve"] * 60)
    assert living.visit_floor_from == pytest.approx(start.timestamp() - lead)

    freezer.move_to(start - timedelta(seconds=lead - 60))
    await coordinator.async_refresh()
    assert living.visit
    assert living.effective_target == 21.5
    assert not kids.visit  # the others only from the start
    assert kids.effective_target == 21.0
    warmed = [e for e in logbook if e.data["message"] == "Warming the floor ahead of the visit."]
    assert len(warmed) == 1
    await coordinator.async_refresh()
    assert len([e for e in logbook if e.data["message"] == warmed[0].data["message"]]) == 1

    await _advance(hass, freezer, timedelta(hours=1))
    assert hass.states.get(SWITCH).state == "on"
    assert hass.states.get(START).state == "unknown"
    await coordinator.async_refresh()
    assert kids.effective_target == 20.5

    freezer.move_to(end + timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SWITCH).state == "off"
    assert hass.states.get(END).state == "unknown"
    await coordinator.async_refresh()
    assert living.effective_target == 21.0


async def test_end_in_the_past_is_refused(hass: HomeAssistant) -> None:
    entry = _entry()
    await _setup(hass, entry)
    house = entry.runtime_data.house
    past = dt_util.utcnow() - timedelta(hours=1)
    with pytest.raises(ServiceValidationError):
        house.set_visit_times(None, past, strict=True)
    start = dt_util.utcnow() + timedelta(hours=2)
    with pytest.raises(ServiceValidationError):
        house.set_visit_times(start, start - timedelta(hours=1))
    assert not house.visit.on


async def test_panel(hass: HomeAssistant, hass_ws_client) -> None:
    entry = _entry()
    await _setup(hass, entry)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "house_assistant/house/config"})
    visit = (await client.receive_json())["result"]["visit"]
    assert visit["on"] is False
    assert visit["entities"]["switch"] == SWITCH
    assert visit["entities"]["active"] == ACTIVE

    past = (dt_util.now() - timedelta(hours=1)).isoformat()
    await client.send_json({"id": 2, "type": "house_assistant/house/visit", "end": past})
    msg = await client.receive_json()
    assert not msg["success"] and msg["error"]["message"] == "visit_end_in_past"

    end = (dt_util.now() + timedelta(hours=5)).replace(microsecond=0)
    await client.send_json({"id": 3, "type": "house_assistant/house/visit", "end": end.isoformat()})
    msg = await client.receive_json()
    assert msg["success"], msg
    assert msg["result"]["visit"]["on"] is True
    assert dt_util.parse_datetime(msg["result"]["visit"]["end"]) == end
    assert hass.states.get(ACTIVE).state == "on"

    await client.send_json({"id": 4, "type": "house_assistant/house/visit", "clear": True})
    msg = await client.receive_json()
    assert msg["success"], msg
    assert msg["result"]["visit"]["on"] is False
    assert msg["result"]["visit"]["end"] is None


async def test_spontaneous_warmup_persists_and_ends_on_time(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    entry = _entry()
    await _setup(hass, entry, temp=21.8)
    await _switch(hass, SWITCH, True)
    c = _coordinator(entry)
    await c.async_refresh()
    activation = c.visit_state.activated_at
    assert activation == dt_util.utcnow().timestamp()
    assert c.areas["living"].status == AreaStatus.VISIT_WARMUP
    assert c.areas["living"].visit_pulses
    assert c.current_day["visit"]

    freezer.tick(timedelta(minutes=20))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    c = _coordinator(entry)
    await c.async_refresh()
    assert c.visit_state.activated_at == activation
    assert c.areas["living"].status == AreaStatus.VISIT_WARMUP
    assert c.areas["living"].decision.want_on

    freezer.tick(timedelta(minutes=40))
    await c.async_refresh()
    assert c.areas["living"].runtime.visit_warmup_done
    assert c.areas["living"].status != AreaStatus.VISIT_WARMUP
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    c = _coordinator(entry)
    assert c.visit_state.activated_at == activation
    assert c.areas["living"].runtime.visit_warmup_done
    assert c.areas["living"].status != AreaStatus.VISIT_WARMUP

    await _switch(hass, SWITCH, False)
    await c.async_refresh()
    assert c.visit_state.activated_at is None
    assert not c.areas["living"].runtime.visit_warmup_done
    await _switch(hass, SWITCH, True)
    await c.async_refresh()
    assert c.areas["living"].status == AreaStatus.VISIT_WARMUP
    assert c.visit_state.activated_at > activation


@pytest.mark.parametrize("dead_time,reserve,lead", [(60, 0, 3600), (5400, 30, 7200)])
async def test_planned_warmup_window_continuous_at_night(
    hass: HomeAssistant, freezer, dead_time, reserve, lead
) -> None:
    from custom_components.house_assistant.heating.logic.controller import LearnedValues

    freezer.move_to(NIGHT)
    entry = _entry()
    await _setup(hass, entry, temp=21.8)
    c = _coordinator(entry)
    room = c.areas["living"]
    start = dt_util.utcnow().timestamp() + 3 * 3600
    c.visit_start = start
    c.opts["preheat_reserve"] = reserve
    c._update_visit(False, start - lead - 1)
    learned = LearnedValues(dead_time_s=dead_time)
    c._visit(room, start - lead - 1, learned)
    assert room.visit_floor_from == start - lead
    assert not room.visit
    for offset in (0, 15 * 60, 30 * 60, lead - 1):
        c._visit(room, start - lead + offset, learned)
        assert room.visit
        assert room.visit_warmup  # no 15 min pulse cutoff, even at night
    # Safety cap ends this visit's warmup, including across restart serialization.
    room.temp = 22.5  # target 21.5 + 1.0: still allowed
    c._visit(room, start - 60, learned)
    assert room.visit_warmup
    room.temp = 22.6
    c._visit(room, start - 60, learned)
    assert not room.visit_warmup
    assert room.runtime.visit_warmup_done
    from custom_components.house_assistant.heating.logic.controller import AreaRuntime

    room.runtime = AreaRuntime.from_dict(room.runtime.as_dict())
    room.temp = 21.8
    c._visit(room, start - 30, learned)
    assert not room.visit_warmup


@pytest.mark.parametrize("first_tick_s", [0, 30])
async def test_completed_planned_warmup_not_repeated_after_restart(
    hass: HomeAssistant, freezer, first_tick_s
) -> None:
    freezer.move_to(DAY)
    entry = _entry()
    await _setup(hass, entry, temp=21.8)
    c = _coordinator(entry)
    start = dt_util.utcnow() + timedelta(hours=2)
    await hass.services.async_call(
        "datetime", "set_value", {"entity_id": START, "datetime": start}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    freezer.move_to(start - timedelta(hours=1) + timedelta(seconds=first_tick_s))
    # Permit the initial switch-on; the existing switch guard is tested separately.
    room = c.areas["living"]
    await c.async_refresh()
    assert room.status == AreaStatus.VISIT_WARMUP
    assert room.runtime.visit_warmup_started_at == dt_util.utcnow().timestamp()
    for minute in range(1, 60):
        freezer.move_to(
            start - timedelta(hours=1) + timedelta(minutes=minute, seconds=first_tick_s)
        )
        await c.async_refresh()
        assert room.status == AreaStatus.VISIT_WARMUP
        assert room.decision.want_on
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    c = _coordinator(entry)
    assert (
        c.areas["living"].runtime.visit_warmup_started_at == start.timestamp() - 3600 + first_tick_s
    )
    await _advance(hass, freezer, timedelta(seconds=60 - first_tick_s))
    await c.async_refresh()
    assert c.visit
    assert c.visit_start is None  # house clears the plan at activation
    assert c.visit_state.beginning == start.timestamp()
    assert c.areas["living"].runtime.visit_warmup_done
    assert c.areas["living"].status != AreaStatus.VISIT_WARMUP
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    c = _coordinator(entry)
    assert c.areas["living"].runtime.visit_warmup_done
    assert c.areas["living"].status != AreaStatus.VISIT_WARMUP


async def test_floor_first_two_hours_and_night(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    entry = _entry()
    await _setup(hass, entry, temp=21.8)
    await _switch(hass, SWITCH, True)
    c = _coordinator(entry)
    await c.async_refresh()
    room = c.areas["living"]
    start = c.visit_state.beginning
    room.runtime.visit_warmup_done = True
    for minutes, expected in ((0, 30), (60, 30), (119, 30), (120, 15), (180, 15)):
        pulse, cap = c._visit(room, start + minutes * 60, room.learned_values)
        assert pulse == expected
        assert cap == 0.5
    c.opts["visit_floor_minutes"] = 45
    assert c._visit(room, start + 3600, room.learned_values)[0] == 45
    c.opts["visit_floor_minutes"] = 0
    assert c._visit(room, start + 3600, room.learned_values)[0] == 30
    assert c._visit(room, start + 7200, room.learned_values)[0] == 0
    freezer.move_to(NIGHT)
    assert c._visit(room, dt_util.utcnow().timestamp(), room.learned_values)[0] == 0


async def test_spontaneous_warmup_at_night_and_vacation_priority(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(NIGHT)
    entry = _entry()
    await _setup(hass, entry, temp=21.8)
    await _switch(hass, SWITCH, True)
    c = _coordinator(entry)
    await c.async_refresh()
    room = c.areas["living"]
    assert room.status == AreaStatus.VISIT_WARMUP
    assert room.decision.want_on
    await _switch(hass, VACATION, True)
    await c.async_refresh()
    assert not room.visit_warmup
    assert not room.decision.want_on
    await c._tick_area(room, dt_util.utcnow().timestamp(), 1, True, None)
    assert room.status == AreaStatus.VACATION


async def test_late_planned_warmup_gets_hour_from_activation(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    entry = _entry()
    await _setup(hass, entry, temp=21.8)
    c = _coordinator(entry)
    room = c.areas["living"]
    start = dt_util.utcnow().timestamp() + 3600
    c.visit_start = start
    c._update_visit(False, start - 1800)
    c._visit(room, start - 1800, room.learned_values)
    assert room.visit_warmup
    room.runtime.visit_warmup_started_at = start - 1800
    c.visit_start = None
    c._update_visit(True, start)
    c.visit = True
    c._visit(room, start, room.learned_values)
    assert room.visit_warmup
    c._visit(room, start + 3599, room.learned_values)
    assert room.visit_warmup
    c._visit(room, start + 3600, room.learned_values)
    assert not room.visit_warmup
    assert room.runtime.visit_warmup_done


async def test_vacation_interrupts_evidence_of_planned_warmup(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    entry = _entry()
    await _setup(hass, entry, temp=21.8)
    c = _coordinator(entry)
    room = c.areas["living"]
    now = dt_util.utcnow().timestamp()
    c.visit_start = now + 3600
    c._update_visit(False, now)
    room.runtime.visit_warmup_started_at = now
    c.vacation = True
    await c._control_area(room, now + 600, 1, True, None)
    assert not room.visit_warmup
    assert not room.decision.want_on
    assert room.runtime.visit_warmup_started_at is None
    assert not room.runtime.visit_warmup_done


async def test_planned_warmup_with_open_window(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    hass.states.async_set("binary_sensor.living_window", "on")
    logbook = async_capture_events(hass, EVENT_LOGBOOK)
    entry = _entry(windows=("living",))
    await _setup(hass, entry, temp=21.8)
    c = _coordinator(entry)
    start = dt_util.utcnow() + timedelta(hours=2)
    await hass.services.async_call(
        "datetime", "set_value", {"entity_id": START, "datetime": start}, blocking=True
    )
    room = c.areas["living"]
    for minute in range(60):
        freezer.move_to(start - timedelta(hours=1) + timedelta(minutes=minute))
        await c.async_refresh()
        assert room.window_open
        assert room.status == AreaStatus.VISIT_WARMUP
        assert room.decision.want_on
    await _advance(hass, freezer, timedelta(minutes=1))
    await c.async_refresh()
    assert c.visit
    assert room.runtime.visit_warmup_done
    assert room.learner.track_airing is None
    assert room.learner.track_recovery is None
    assert not any(
        "window" in e.data.get("message", "").lower()
        and "paus" in e.data.get("message", "").lower()
        for e in logbook
    )


async def test_reduce_room_stays_blocked_by_open_window(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(DAY)
    hass.states.async_set("binary_sensor.kids_window", "on")
    entry = _entry(windows=("kids",))
    await _setup(hass, entry, temp=18.0)
    c = _coordinator(entry)
    start = dt_util.utcnow() + timedelta(hours=2)
    await hass.services.async_call(
        "datetime", "set_value", {"entity_id": START, "datetime": start}, blocking=True
    )
    await _advance(hass, freezer, timedelta(hours=2))
    for _minute in range(20):
        freezer.tick(timedelta(minutes=1))
        await c.async_refresh()
    room = c.areas["kids"]
    assert room.visit and room.window_open
    assert room.temp < room.effective_target
    assert room.status == AreaStatus.WINDOW_OPEN
    assert not room.decision.want_on
