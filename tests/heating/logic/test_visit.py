"""Floor pulses of a visit in the per area controller."""

import pytest

from custom_components.house_assistant.heating.logic.controller import (
    AreaRuntime,
    AreaSettings,
    AreaStatus,
    ControlInput,
    ControlParams,
    LearnedValues,
    floor_pulse,
    step,
)

PARAMS = ControlParams()
SETTINGS = AreaSettings(min_on_s=300, min_off_s=300)
# a warm room: the thermostat alone would never switch on
LEARNED = LearnedValues(cool_rate_kph=0.1, dead_time_s=3600, overshoot_k=0.3)
NOW = 100_000.0


def _input(**kwargs) -> ControlInput:
    base = {
        "now": NOW,
        "temp": 22.1,
        "target": 22.0,
        "hvac_on": True,
        "season_active": True,
        "heating_day": True,
        "frost_temp": 7.0,
        "window_open": False,
        "switch_on": False,
        "last_switch_change": NOW - 7200,
        "visit": True,
        "floor_minutes": 15.0,
        "floor_cap": 22.5,
    }
    base.update(kwargs)
    return ControlInput(**base)


def test_pulse_starts_when_off_long_enough() -> None:
    assert floor_pulse(_input())
    assert floor_pulse(_input(last_switch_change=NOW - 45 * 60))
    assert not floor_pulse(_input(last_switch_change=NOW - 44 * 60))
    assert floor_pulse(_input(last_switch_change=None))


def test_pulse_runs_its_minutes() -> None:
    assert floor_pulse(_input(switch_on=True, last_switch_change=NOW - 14 * 60))
    assert not floor_pulse(_input(switch_on=True, last_switch_change=NOW - 15 * 60))


def test_no_pulse_without_visit_minutes_or_too_warm() -> None:
    assert not floor_pulse(_input(visit=False))
    assert not floor_pulse(_input(floor_minutes=0))  # night or switched off
    assert not floor_pulse(_input(temp=22.6))
    assert floor_pulse(_input(temp=22.5))
    assert not floor_pulse(_input(temp=None))


def test_step_pulse_status_and_idle_visit() -> None:
    rt = AreaRuntime()
    decision = step(_input(), PARAMS, SETTINGS, LEARNED, rt)
    assert decision.want_on
    assert decision.status == AreaStatus.VISIT_FLOOR

    decision = step(_input(last_switch_change=NOW - 600), PARAMS, SETTINGS, LEARNED, rt)
    assert not decision.want_on
    assert decision.status == AreaStatus.VISIT


def test_thermostat_demand_wins_over_the_pulse_status() -> None:
    decision = step(_input(temp=20.5), PARAMS, SETTINGS, LEARNED, AreaRuntime())
    assert decision.want_on
    assert decision.status == AreaStatus.HEATING


@pytest.mark.parametrize("floor_minutes,expected", [(15, 45), (30, 90)])
def test_pulses_over_hours(floor_minutes: float, expected: int) -> None:
    """Simulate the real switch following hourly visit pulse decisions."""
    rt = AreaRuntime()
    switch_on, changed, on_minutes = False, NOW - 7200, 0
    for minute in range(180):
        now = NOW + minute * 60
        data = _input(
            now=now, switch_on=switch_on, last_switch_change=changed, floor_minutes=floor_minutes
        )
        decision = step(data, PARAMS, SETTINGS, LEARNED, rt)
        if decision.may_switch and decision.want_on != switch_on:
            switch_on, changed = decision.want_on, now
        on_minutes += switch_on
    assert on_minutes == expected


def test_pulse_never_overrides_protection() -> None:
    cases = (
        ({"hvac_on": False}, AreaStatus.OFF),
        ({"season_active": False}, AreaStatus.OUT_OF_SEASON),
        ({"temp": None}, AreaStatus.SENSOR_ERROR),
    )
    for changes, status in cases:
        decision = step(_input(**changes), PARAMS, SETTINGS, LEARNED, AreaRuntime())
        assert not decision.want_on
        assert decision.status == status
    decision = step(_input(window_open=True), PARAMS, SETTINGS, LEARNED, AreaRuntime())
    assert decision.want_on
    assert decision.status == AreaStatus.VISIT_FLOOR


@pytest.mark.parametrize("mode", ["open", "paused", "short", "long"])
@pytest.mark.parametrize("warmup", [True, False])
def test_visit_heat_during_airing(mode: str, warmup: bool) -> None:
    rt = AreaRuntime()
    changes = {"temp": 20.5, "visit_warmup": warmup}
    if mode in ("open", "paused"):
        changes["window_open"] = True
        if mode == "paused":
            rt.window_open_since = NOW - 3600
    else:
        rt.recovery_until = NOW + 1800
        rt.short_recovery = mode == "short"
    decision = step(_input(**changes), PARAMS, SETTINGS, LEARNED, rt)
    assert decision.want_on
    assert decision.status == (AreaStatus.VISIT_WARMUP if warmup else AreaStatus.VISIT_FLOOR)


@pytest.mark.parametrize("mode", ["paused", "short", "long"])
def test_no_pulse_keeps_window_status(mode: str) -> None:
    rt = AreaRuntime()
    changes = {"floor_minutes": 0, "temp": 20.5}
    if mode == "paused":
        rt.window_open_since = NOW - 3600
        changes["window_open"] = True
    else:
        rt.recovery_until = NOW + 1800
        rt.short_recovery = mode == "short"
    decision = step(_input(**changes), PARAMS, SETTINGS, LEARNED, rt)
    assert not decision.want_on
    assert decision.status == (AreaStatus.WINDOW_OPEN if mode == "paused" else AreaStatus.RECOVERY)


def test_frost_protection_stays() -> None:
    decision = step(_input(temp=5.0, hvac_on=False), PARAMS, SETTINGS, LEARNED, AreaRuntime())
    assert decision.want_on
    assert decision.status == AreaStatus.FROST_PROTECTION


def test_no_heating_day_without_the_visit_flag() -> None:
    # the coordinator passes heating_day for a warm floor; without it nothing runs
    decision = step(_input(heating_day=False), PARAMS, SETTINGS, LEARNED, AreaRuntime())
    assert not decision.want_on
    assert decision.status == AreaStatus.NO_HEATING_DAY


def test_visit_days_are_no_rule_errors() -> None:
    from custom_components.house_assistant.heating.logic import heating_day as hd

    day = {"final": True, "source": "rule", "rule": True, "ai": None, "err_rule": "B"}
    history = [
        hd.DayRecord(date="2026-11-20", **day),
        hd.DayRecord(date="2026-11-21", visit=True, **day),
    ]
    assert hd.rule_errors(history, 7) == 1
    # stored and loaded again
    assert hd.DayRecord.from_dict(history[1].as_dict()).visit


def test_visit_warmup_is_continuous_and_respects_temperature_limit() -> None:
    # Unlike a pulse, a warmup does not stop after 15 min or at the +0.5 K pulse cap.
    for minute in range(60):
        data = _input(
            now=NOW + minute * 60,
            visit_warmup=True,
            floor_minutes=0,
            temp=23.0,
            switch_on=True,
            last_switch_change=NOW,
            heating_day=False,
        )
        decision = step(data, PARAMS, SETTINGS, LEARNED, AreaRuntime())
        assert decision.want_on
        assert decision.status == AreaStatus.VISIT_WARMUP
    decision = step(_input(visit_warmup=True, temp=23.1), PARAMS, SETTINGS, LEARNED, AreaRuntime())
    assert not decision.want_on
    assert decision.status != AreaStatus.VISIT_WARMUP


def test_visit_warmup_preserves_minimum_switch_times() -> None:
    for on in (False, True):
        decision = step(
            _input(visit_warmup=True, switch_on=on, last_switch_change=NOW - 60),
            PARAMS,
            SETTINGS,
            LEARNED,
            AreaRuntime(),
        )
        assert decision.want_on
        assert not decision.may_switch


def test_visit_warmup_preserves_safety_priority() -> None:
    cases = (
        ({"temp": None}, AreaStatus.SENSOR_ERROR, False),
        ({"temp": 5.0, "hvac_on": False}, AreaStatus.FROST_PROTECTION, True),
        ({"hvac_on": False}, AreaStatus.OFF, False),
        ({"season_active": False}, AreaStatus.OUT_OF_SEASON, False),
        ({"vacation": True}, AreaStatus.VACATION, False),
    )
    for changes, status, want_on in cases:
        decision = step(
            _input(visit_warmup=True, **changes), PARAMS, SETTINGS, LEARNED, AreaRuntime()
        )
        assert decision.status == status
        assert decision.want_on == want_on


def test_visit_state_activation_plan_and_restart() -> None:
    from custom_components.house_assistant.heating.logic.visit import VisitState

    state = VisitState()
    assert state.update(False, NOW + 7200, NOW)
    assert not state.update(True, None, NOW + 7200)
    assert state.beginning == NOW + 7200
    restored = VisitState(**state.as_dict())
    assert not restored.update(True, None, NOW + 8100)
    assert restored.activated_at == NOW + 7200
    assert restored.update(False, None, NOW + 9000)
    assert restored.beginning is None
    assert not restored.update(True, None, NOW + 9100)
    assert restored.beginning == NOW + 9100


def test_visit_state_unknown_activation_fallback() -> None:
    from custom_components.house_assistant.heating.logic.visit import VisitState

    state = VisitState()
    state.update(True, NOW - 600, NOW)
    assert state.beginning == NOW - 600
    unknown = VisitState()
    unknown.update(True, None, NOW)
    assert unknown.beginning == NOW


def test_visit_state_missing_activation_after_restart_and_plan_changes() -> None:
    from custom_components.house_assistant.heating.logic.visit import VisitState

    state = VisitState.from_dict({"active": True, "planned_start": NOW - 600})
    assert not state.update(True, None, NOW)
    assert state.activated_at == NOW - 600
    assert state.update(False, NOW + 7200, NOW + 100)
    assert state.update(False, NOW + 8000, NOW + 200)  # replaced plan
    assert state.update(False, None, NOW + 300)  # cancelled plan
    assert state.activated_at is None
    assert state.planned_start is None
