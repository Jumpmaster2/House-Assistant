"""Control decision for one heating area (pure logic, called every tick)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from enum import StrEnum
from typing import Any

from ...core.store_validation import checked, checked_fields, dataclass_schema
from .peaks import (
    PEAK_CARRY_MAX_S,
    PEAK_PASSED_K,
    PEAK_STALL_RISE_K,
    peak_quiet,
    peak_stalled,
)

FROST_HYSTERESIS = 0.5  # K above the frost limit before frost protection ends
RECOVERED_MARGIN = 0.1  # K below the temperature before airing counts as recovered
FORCE_ON_BELOW = 1.0  # K below target: heat regardless of predictions
VISIT_WARMUP_S = 3600.0  # fixed continuous floor warmup, never AI-adjusted
VISIT_WARMUP_MAX_OVER = 1.0  # K above the visit target
FLOOR_PULSE_PERIOD_S = 3600.0  # the floor pulses of a visit: run time per hour
EPS = 1e-6  # tolerance for comparing sensor values in 0.1 K steps (21.0 - 0.1 > 20.9)


class AreaStatus(StrEnum):
    """Status shown per area."""

    OFF = "off"
    OUT_OF_SEASON = "out_of_season"
    NO_HEATING_DAY = "no_heating_day"
    IDLE = "idle"
    HEATING = "heating"
    WINDOW_OPEN = "window_open"
    RECOVERY = "recovery"
    FROST_PROTECTION = "frost_protection"
    VACATION = "vacation"
    PREHEAT = "preheat"
    VISIT = "visit"
    VISIT_FLOOR = "visit_floor"
    VISIT_WARMUP = "visit_warmup"
    EMERGENCY = "emergency"
    SENSOR_ERROR = "sensor_error"
    ACTUATOR_UNAVAILABLE = "actuator_unavailable"
    NO_CIRCUIT = "no_circuit"


@dataclass(slots=True)
class ControlParams:
    """Policy parameters of one area. The AI may adjust them within limits."""

    hysteresis_on: float = 0.2
    hysteresis_off: float = 0.0
    overshoot_factor: float = 1.0
    lead_factor: float = 1.0
    sun_factor: float = 1.0
    pipe_factor: float = 1.0
    window_delay_min: float = 5.0
    recovery_bias_min: float = 0.0
    puffer: float = 0.7
    short_airing_min: float = 1.0  # shorter airings are ignored; 0 = every airing counts
    short_recovery_percent: float = 50.0  # share of the recovery time held after short airing

    def as_dict(self) -> dict[str, float]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None, **defaults: float) -> ControlParams:
        data = checked_fields(data, dataclass_schema(cls))
        params = cls(**defaults)
        if data:
            for f in fields(cls):
                if f.name in data:
                    try:
                        setattr(params, f.name, float(data[f.name]))
                    except (TypeError, ValueError):
                        continue
        return params


@dataclass(slots=True)
class AreaSettings:
    """Fixed settings of one area (from configuration)."""

    min_on_s: float = 600.0
    min_off_s: float = 600.0
    emergency_enabled: bool = True
    emergency_delta: float = 1.0
    emergency_duration_s: float = 45 * 60.0
    emergency_window_quiet_s: float = 30 * 60.0
    force_on_below: float = FORCE_ON_BELOW  # K below target: heat regardless of predictions


@dataclass(slots=True)
class LearnedValues:
    """Snapshot of learned values used for one decision."""

    cool_rate_kph: float = 0.05  # positive: room cools without heating
    heat_rate_kph: float = 0.5
    dead_time_s: float = 1800.0
    recovery_s: float = 1800.0
    overshoot_k: float = 0.0  # expected overshoot if switched off now
    pipe_rate_kph: float = 0.0  # gain from the other circuits, already scaled
    pv_plan_kw: float = 0.0  # PV power expected over the lead time (used in cool_rate_kph)
    recovery_mean_s: float | None = None

    @property
    def effective_recovery_mean_s(self) -> float:
        """Return the mean recovery time, falling back to the per-airing value."""
        return self.recovery_s if self.recovery_mean_s is None else self.recovery_mean_s


@dataclass
class AreaRuntime:
    """Controller memory, persisted across restarts."""

    window_open_since: float | None = None
    temp_before_open: float | None = None
    window_paused: bool = False
    recovery_until: float | None = None
    recovery_min_until: float | None = None
    short_recovery: bool = False  # recovery after airing shorter than the window delay
    last_window_change: float | None = None
    below_emergency_since: float | None = None
    emergency_active: bool = False
    frost_active: bool = False
    heating_since: float | None = None
    visit_warmup_started_at: float | None = None  # planned warmup observed by this area
    visit_warmup_done: bool = False  # also latched when the temperature cap aborts it
    # Overshoot carried over a switch-off: the floor keeps warming the room for a while.
    was_on: bool = False
    last_peak: float | None = None  # expected peak on the last tick with the circuit on
    carry_peak: float | None = None  # expected peak after switch-off, until it has arrived
    carry_max: float | None = None  # highest temperature seen since switch-off
    carry_since: float | None = None
    carry_last_rise: float | None = None  # time of the last meaningful new maximum
    carry_rise_max: float | None = None  # reference for cumulative small sensor steps
    events: list[str] = field(default_factory=list)

    # Not stored and not restored: after a restart a stale peak must not start a carry
    # (a carry already running keeps its real start time and expires on schedule).
    TRANSIENT = ("events", "was_on", "last_peak")

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for name in self.TRANSIENT:
            data.pop(name)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> AreaRuntime:
        data = checked(data, dataclass_schema(cls))
        runtime = cls()
        if data:
            for f in fields(cls):
                if f.name not in cls.TRANSIENT and f.name in data:
                    setattr(runtime, f.name, data[f.name])
        return runtime


@dataclass(slots=True)
class ControlInput:
    """Everything the controller needs for one decision."""

    now: float
    temp: float | None
    target: float
    hvac_on: bool
    season_active: bool
    heating_day: bool
    frost_temp: float
    window_open: bool
    switch_on: bool
    last_switch_change: float | None
    vacation: bool = False
    preheat: bool = False
    # visit: the floor of this area is kept warm (raised target already in ``target``)
    visit: bool = False
    visit_warmup: bool = False
    floor_minutes: float = 0.0  # pulse run time per hour now, 0 = no pulses (e.g. night)
    floor_cap: float | None = None  # no pulses above this temperature


@dataclass(slots=True)
class ControlDecision:
    """Result of one controller step."""

    want_on: bool
    status: AreaStatus
    may_switch: bool
    predicted_temp: float | None = None
    expected_peak: float | None = None


def _may_switch(data: ControlInput, settings: AreaSettings) -> bool:
    if data.last_switch_change is None:
        return True
    elapsed = data.now - data.last_switch_change
    if elapsed < 0:
        # Clock jumped backwards: do not block the circuit forever.
        return True
    return elapsed >= (settings.min_on_s if data.switch_on else settings.min_off_s)


def _update_window(
    data: ControlInput, params: ControlParams, learned: LearnedValues, rt: AreaRuntime
) -> bool:
    """Track window state. Returns True while recovering after airing.

    Airing shorter than the window delay but at least ``short_airing_min`` starts a
    short recovery: a fixed wait of the mean learned recovery time times
    ``short_recovery_percent``. It ends only when the time has passed, not when the
    temperature is back.
    """
    if data.window_open:
        if rt.window_open_since is None:
            rt.window_open_since = data.now
            if rt.recovery_until is None or rt.temp_before_open is None:
                # Opened again while still recovering: the room has to get back to the
                # temperature before the first airing, not to the lowered one.
                rt.temp_before_open = data.temp
            rt.last_window_change = data.now
            rt.events.append("window_opened")
        if not rt.window_paused and data.now - rt.window_open_since >= params.window_delay_min * 60:
            rt.window_paused = True
            rt.recovery_until = None
            rt.recovery_min_until = None
            rt.short_recovery = False
            rt.events.append("window_pause")
    elif rt.window_open_since is not None:
        rt.events.append("window_closed")
        rt.last_window_change = data.now
        open_s = data.now - rt.window_open_since
        if rt.window_paused:
            recovery = max(0.0, learned.recovery_s + params.recovery_bias_min * 60)
            rt.recovery_until = data.now + recovery
            wait = (
                max(0.0, learned.effective_recovery_mean_s)
                * max(0.0, params.short_recovery_percent)
                / 100
            )
            rt.recovery_min_until = data.now + min(wait, recovery)
            rt.short_recovery = False
            rt.events.append("recovery_start")
        elif open_s >= params.short_airing_min * 60 and params.window_delay_min > 0:
            rt.recovery_min_until = None
            wait = max(0.0, learned.effective_recovery_mean_s) * params.short_recovery_percent / 100
            if wait > 0:
                rt.recovery_until = data.now + wait
                rt.short_recovery = True
                rt.events.append("short_recovery_start")
        rt.window_open_since = None
        rt.window_paused = False

    if rt.recovery_until is None:
        return False
    if rt.short_recovery:
        if data.now >= rt.recovery_until:
            rt.recovery_until = None
            rt.recovery_min_until = None
            rt.short_recovery = False
            rt.events.append("short_recovery_end")
            return False
        return True
    recovered = (
        data.temp is not None
        and rt.temp_before_open is not None
        and data.temp - rt.temp_before_open >= -RECOVERED_MARGIN - EPS
    )
    if data.now >= rt.recovery_until or (
        recovered and (rt.recovery_min_until is None or data.now >= rt.recovery_min_until)
    ):
        rt.recovery_until = None
        rt.recovery_min_until = None
        rt.events.append("recovery_end")
        return False
    return True


def _update_carry(
    data: ControlInput, params: ControlParams, learned: LearnedValues, rt: AreaRuntime
) -> None:
    """Keep residual heat until its peak passes or evidently fails to arrive.

    Initially the floor may still deliver heat. Once its maximum stalls, a phantom
    peak must not keep a cold room waiting through the four-hour absolute limit.
    """
    if data.switch_on:
        rt.was_on = True
        rt.carry_peak = None
        return
    if rt.was_on:
        rt.was_on = False
        rt.carry_peak = rt.last_peak
        rt.carry_max = data.temp
        rt.carry_since = (
            data.last_switch_change
            if data.last_switch_change is not None and data.last_switch_change <= data.now
            else data.now
        )
        rt.carry_last_rise = rt.carry_since
        rt.carry_rise_max = data.temp
        rt.last_peak = None
    if rt.carry_peak is None:
        return
    expired = rt.carry_since is None or data.now - rt.carry_since >= PEAK_CARRY_MAX_S
    if expired:
        rt.carry_peak = None
        return
    if data.temp is None:
        return
    # Older stores lack the progress fields; retain their original switch-off time.
    if rt.carry_last_rise is None:
        rt.carry_last_rise = rt.carry_since
    if rt.carry_rise_max is None:
        rt.carry_rise_max = rt.carry_max if rt.carry_max is not None else data.temp
    if data.temp - rt.carry_rise_max >= PEAK_STALL_RISE_K - EPS:
        rt.carry_last_rise = data.now
        rt.carry_rise_max = data.temp
    rt.carry_max = data.temp if rt.carry_max is None else max(rt.carry_max, data.temp)
    stalled = peak_stalled(data.now, rt.carry_since, rt.carry_last_rise, learned.dead_time_s)
    # A cold room must not wait another dead time for an already stalled phantom peak.
    cold_stall = data.temp < data.target - params.hysteresis_on and peak_quiet(
        data.now, rt.carry_last_rise, learned.dead_time_s
    )
    if stalled or cold_stall or data.temp - rt.carry_max <= -PEAK_PASSED_K + EPS:
        rt.carry_peak = None


def predict_temp(
    data: ControlInput,
    params: ControlParams,
    learned: LearnedValues,
    carry_peak: float | None = None,
    *,
    include_pipe: bool = True,
) -> float:
    """Temperature expected after the lead time (dead time scaled by the lead factor).

    ``carry_peak`` is the peak expected from the heat still in the floor after a
    switch-off; while it is pending the prediction starts from it, not from the
    current temperature.
    """
    assert data.temp is not None
    lead_h = learned.dead_time_s * params.lead_factor / 3600.0
    basis = data.temp if data.switch_on or carry_peak is None else max(data.temp, carry_peak)
    pipe = learned.pipe_rate_kph if include_pipe else 0.0
    return basis + (pipe - learned.cool_rate_kph) * lead_h


def emergency_limit(target: float, params: ControlParams, settings: AreaSettings) -> float:
    """Expected temperature below which the emergency rule counts: at least the thermostat's
    own switch-on threshold, or the rule would fire without the thermostat heating."""
    return target - max(settings.emergency_delta, params.hysteresis_on)


def _update_emergency(
    data: ControlInput,
    params: ControlParams,
    settings: AreaSettings,
    learned: LearnedValues,
    rt: AreaRuntime,
) -> None:
    """Emergency rule on days without heating: expected to stay clearly too cold, no airing.

    The temperature expected after the lead time counts, not the current one: heating
    shows only after the dead time, so judging the current temperature would leave the
    room too cold for the persistence plus that dead time. Same prediction as the
    thermostat, so the two agree.
    """
    if not settings.emergency_enabled or data.temp is None or rt.emergency_active:
        return
    quiet = (
        rt.last_window_change is None
        or data.now - rt.last_window_change >= settings.emergency_window_quiet_s
    )
    # Preserve the emergency threshold independently of incidental pipe heat.
    predicted = predict_temp(data, params, learned, rt.carry_peak, include_pipe=False)
    # Never while the room is still above target, however steep the learned cooling.
    cold = data.temp < data.target and predicted < emergency_limit(data.target, params, settings)
    if cold and quiet and not data.window_open:
        if rt.below_emergency_since is None:
            rt.below_emergency_since = data.now
        elif data.now - rt.below_emergency_since >= settings.emergency_duration_s:
            rt.emergency_active = True
            rt.events.append("emergency")
    else:
        rt.below_emergency_since = None


def thermostat(
    data: ControlInput,
    params: ControlParams,
    learned: LearnedValues,
    carry_peak: float | None = None,
    force_on_below: float = FORCE_ON_BELOW,
) -> tuple[bool, float, float]:
    """Predictive on/off decision. Returns (want_on, predicted_temp, expected_peak).

    ``carry_peak`` is the peak expected from the heat still in the floor after a
    switch-off (see ``predict_temp``).
    """
    assert data.temp is not None
    predicted = predict_temp(data, params, learned, carry_peak)
    peak = (
        data.temp
        + learned.overshoot_k * params.overshoot_factor
        + learned.pipe_rate_kph * learned.dead_time_s * params.lead_factor / 3600.0
    )
    if not data.switch_on and carry_peak is not None:
        peak = max(peak, carry_peak)  # the peak still expected from the last run
    on_threshold = data.target - params.hysteresis_on
    off_threshold = data.target + params.hysteresis_off
    if data.temp < data.target - force_on_below:
        want = True
    elif data.switch_on:
        want = peak < off_threshold
    else:
        want = predicted < on_threshold
    return want, round(predicted, 2), round(peak, 2)


def floor_pulse(data: ControlInput) -> bool:
    """Should the circuit run to keep the floor warm for a visit?

    Within an hour the circuit runs at least ``floor_minutes``: a run is kept on until
    it has lasted that long, the next one starts once the circuit has been off for the
    rest of the hour. A run of the thermostat counts the same, so it delays the next
    pulse. Too warm a room (above ``floor_cap``) gets no pulse.
    """
    if not data.visit or data.floor_minutes <= 0 or data.temp is None:
        return False
    if data.floor_cap is not None and data.temp > data.floor_cap + EPS:
        return False
    run_s = min(data.floor_minutes * 60, FLOOR_PULSE_PERIOD_S)
    if data.last_switch_change is None:
        return True
    elapsed = data.now - data.last_switch_change
    if elapsed < 0:
        return True  # clock jumped backwards
    if data.switch_on:
        return elapsed < run_s
    return elapsed >= FLOOR_PULSE_PERIOD_S - run_s


def step(
    data: ControlInput,
    params: ControlParams,
    settings: AreaSettings,
    learned: LearnedValues,
    rt: AreaRuntime,
) -> ControlDecision:
    """Decide whether the circuit of one area should be on."""
    rt.events.clear()
    may_switch = _may_switch(data, settings)
    _update_carry(data, params, learned, rt)
    recovering = _update_window(data, params, learned, rt)

    if data.temp is None:
        return ControlDecision(False, AreaStatus.SENSOR_ERROR, may_switch)

    if data.temp < data.frost_temp:
        if not rt.frost_active:
            rt.events.append("frost_start")
        rt.frost_active = True
    elif rt.frost_active and data.temp >= data.frost_temp + FROST_HYSTERESIS:
        rt.frost_active = False
        rt.events.append("frost_end")
    if rt.frost_active:
        return ControlDecision(True, AreaStatus.FROST_PROTECTION, may_switch)

    if not data.hvac_on:
        return ControlDecision(False, AreaStatus.OFF, may_switch)
    if not data.season_active:
        return ControlDecision(False, AreaStatus.OUT_OF_SEASON, may_switch)
    # Short airing: a window open shorter than the window delay, or the short recovery
    # after it, must not switch the circuit on. A running circuit keeps its normal logic.
    hold = data.window_open or (recovering and rt.short_recovery)

    warmup = (
        data.visit
        and data.visit_warmup
        and not data.vacation
        and data.temp <= data.target + VISIT_WARMUP_MAX_OVER + EPS
    )
    blocked = rt.window_paused or (recovering and not rt.short_recovery)
    visit_pulse = not data.vacation and floor_pulse(data)
    if blocked and not warmup and not visit_pulse:
        status = AreaStatus.WINDOW_OPEN if rt.window_paused else AreaStatus.RECOVERY
        return ControlDecision(False, status, may_switch)
    if not data.heating_day and not warmup:
        _update_emergency(data, params, settings, learned, rt)
        if not rt.emergency_active:
            return ControlDecision(False, AreaStatus.NO_HEATING_DAY, may_switch)

    # Emergency operation keeps its previous thermostat behavior as well as its trigger.
    control_learned = learned if data.heating_day else replace(learned, pipe_rate_kph=0.0)
    want, predicted, peak = thermostat(
        data, params, control_learned, rt.carry_peak, settings.force_on_below
    )
    pulse = not warmup and visit_pulse and (not want or blocked or (hold and not data.switch_on))
    want = want or warmup or pulse
    if data.switch_on:
        # Carry only the own circuit's residual heat; external sources are read
        # afresh each tick and must not survive their switch-off in carry_peak.
        rt.last_peak = round(data.temp + learned.overshoot_k * params.overshoot_factor, 2)
    if hold and want and not data.switch_on and not (warmup or pulse):
        status = AreaStatus.WINDOW_OPEN if data.window_open else AreaStatus.RECOVERY
        return ControlDecision(False, status, may_switch, predicted, peak)
    if warmup:
        status = AreaStatus.VISIT_WARMUP
    elif pulse:
        status = AreaStatus.VISIT_FLOOR
    elif not data.heating_day:
        status = AreaStatus.EMERGENCY
    elif data.preheat:
        status = AreaStatus.PREHEAT
    elif data.vacation:
        status = AreaStatus.VACATION
    elif data.visit and not want:
        status = AreaStatus.VISIT
    else:
        status = AreaStatus.HEATING if want else AreaStatus.IDLE
    return ControlDecision(want, status, may_switch, predicted, peak)


def preheat_start(
    return_ts: float,
    temp: float | None,
    target: float,
    heat_rate_kph: float,
    dead_time_s: float,
    reserve_s: float,
) -> float:
    """Timestamp at which heating for the return has to start."""
    if temp is None:
        return return_ts - dead_time_s - reserve_s - 24 * 3600
    rate = max(heat_rate_kph, 0.05)
    hours = max(0.0, target - temp) / rate
    return return_ts - hours * 3600 - dead_time_s - reserve_s
