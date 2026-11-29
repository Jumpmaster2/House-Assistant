"""Residual heat regression tests: stalled peaks, robust saturation and disturbances."""

from dataclasses import replace

import pytest

from custom_components.house_assistant.core.store_validation import dataclass_schema, validate
from custom_components.house_assistant.heating.logic.ai_policy import overshoot_feedback
from custom_components.house_assistant.heating.logic.controller import (
    AreaRuntime,
    AreaSettings,
    ControlInput,
    ControlParams,
    LearnedValues,
    step,
)
from custom_components.house_assistant.heating.logic.learning import (
    AreaLearner,
    Ewma,
    Sample,
    learner_schema,
)

DEAD = 35 * 60.0


def _input(now=0.0, temp=20.79, **kwargs):
    data = ControlInput(now, temp, 21.5, True, True, True, 7, False, False, 0.0)
    return replace(data, **kwargs)


def _sample(ts, temp=20.79, **kwargs):
    return Sample(ts, temp, False, 0, 0, False, **kwargs)


def _step(rt, now, temp=20.79, target=21.5, dead=DEAD):
    return step(
        _input(now, temp, target=target),
        ControlParams(lead_factor=2),
        AreaSettings(),
        LearnedValues(dead_time_s=dead, cool_rate_kph=0.05),
        rt,
    )


def _carry():
    return AreaRuntime(
        carry_peak=21.5, carry_max=20.79, carry_since=0.0, carry_last_rise=0.0, carry_rise_max=20.79
    )


def test_live_cold_room_restarts_within_two_dead_times():
    rt = _carry()
    # The predicted 21.5 C never arrives: real peak is only 20.98 C.
    for minute in range(71):
        temp = round(20.79 + min(minute, 25) * 0.19 / 25, 2)
        decision = _step(rt, minute * 60, temp)
        if decision.want_on:
            break
    assert 35 <= minute <= 70
    assert decision.may_switch and rt.carry_peak is None
    assert decision.predicted_temp < 21.3


def test_flat_cold_carry_ends_after_one_quiet_dead_time():
    rt = _carry()
    assert not _step(rt, DEAD - 1).want_on
    assert _step(rt, DEAD).want_on
    assert rt.carry_peak is None


def test_stall_ends_carry_even_when_not_currently_below_on_threshold():
    rt = _carry()
    assert not _step(rt, DEAD, target=20.9).want_on
    assert rt.carry_peak is not None
    _step(rt, 2 * DEAD, target=20.9)
    assert rt.carry_peak is None


def test_sensor_jitter_does_not_extend_a_stalled_carry():
    rt = _carry()
    for minute in range(36):
        decision = _step(rt, minute * 60, 20.80 if minute % 2 else 20.79)
    assert rt.carry_peak is None and decision.want_on


def test_cumulative_small_rises_keep_carry_while_peak_is_approaching():
    rt = _carry()
    for minute in range(100):
        _step(rt, minute * 60, 20.79 + minute * 0.01, target=22)
        assert rt.carry_peak is not None


def test_peak_drop_keeps_existing_early_end():
    rt = _carry()
    _step(rt, 60, 20.98)
    assert rt.carry_peak is not None
    assert _step(rt, 120, 20.83).want_on
    assert rt.carry_peak is None  # 0.15 K fall, well before a dead time


@pytest.mark.parametrize("missing_temp", [False, True])
def test_four_hour_limit_even_without_a_stall(missing_temp):
    rt = _carry()
    # Continuous rises, so the stall condition cannot terminate the carry.
    for minute in range(240):
        _step(rt, minute * 60, 20.79 + minute * 0.01, target=25)
        assert rt.carry_peak is not None
    _step(rt, 4 * 3600, None if missing_temp else 23.19, target=25)
    assert rt.carry_peak is None


def test_carry_progress_persists_and_old_runtime_loads():
    rt = _carry()
    _step(rt, 600, 20.90)
    stored = rt.as_dict()
    validate(stored, dataclass_schema(AreaRuntime))
    assert not any(k in stored for k in AreaRuntime.TRANSIENT)
    rt = AreaRuntime.from_dict(stored)
    assert rt.carry_last_rise == 600
    assert _step(rt, 600 + DEAD, 20.90).want_on
    old = AreaRuntime.from_dict({"carry_peak": 21.5, "carry_max": 20.98, "carry_since": 0})
    assert _step(old, 2 * DEAD, 20.98).want_on
    assert old.carry_peak is None


def test_expected_overshoot_saturates_at_dead_time():
    learner = AreaLearner.create(DEAD, 1800)
    learner.overshoot = Ewma(0.2, 10)
    learner.overshoot_rate = Ewma(2.0, 10)  # legacy outliers must not affect prediction
    saturation_h = DEAD / 3600
    assert learner.expected_overshoot(-1) == 0
    assert learner.expected_overshoot(0) == 0
    assert learner.expected_overshoot(saturation_h / 2) == pytest.approx(0.1)
    assert learner.expected_overshoot(saturation_h) == pytest.approx(0.2)
    assert learner.expected_overshoot(1.81) == pytest.approx(0.2)
    assert learner.expected_overshoot(20) == pytest.approx(0.2)
    assert learner.expected_overshoot(20, 1.5) == pytest.approx(0.3)


def _cycle(learner, ts, actual=0.19, run_h=1.81, factor=1.0):
    learner.on_switch(ts, 20.79, False, run_h, overshoot_factor=factor)
    learner.add_sample(_sample(ts + 600, 20.79 + actual))
    learner.add_sample(_sample(ts + 2 * DEAD, 20.79 + actual))
    assert learner.track_off is None


def test_error_feedback_corrects_large_overestimate_in_five_clean_cycles():
    learner = AreaLearner.create(DEAD, 1800)
    learner.overshoot = Ewma(0.71, 100)
    values = []
    for i in range(5):
        _cycle(learner, i * 20000)
        values.append(learner.expected_overshoot(1.81))
    assert values == sorted(values, reverse=True)
    assert values[-1] == pytest.approx(0.19, abs=0.03)
    assert learner.overshoot.count == 105
    feedback = overshoot_feedback(learner.last_overshoot)
    assert feedback["real_peak"] == 20.98
    assert feedback["error_k"] < 0
    assert feedback["expected_peak"] > feedback["real_peak"]


@pytest.mark.parametrize("run_h", [0.17, 0.18, 0.24, 1.0])
def test_single_hot_peak_has_bounded_influence(run_h):
    learner = AreaLearner.create(DEAD, 1800)
    learner.overshoot = Ewma(0.2, 10)
    _cycle(learner, 0, actual=0.89, run_h=run_h)
    assert learner.overshoot.value <= 0.35 + 1e-6
    assert learner.expected_overshoot(2) <= 0.35 + 1e-6
    for i in range(1, 5):
        _cycle(learner, i * 20000, actual=0.2)
    assert learner.expected_overshoot(2) == pytest.approx(0.2, abs=0.02)


def test_feedback_remembers_applied_factor_but_learns_physical_heat():
    learner = AreaLearner.create(DEAD, 1800)
    learner.overshoot = Ewma(0.2, 10)
    learner.on_switch(0, 20.79, False, 2, overshoot_factor=2)
    assert learner.track_off["expected"] == pytest.approx(0.4)
    assert learner.track_off["expected_base"] == pytest.approx(0.2)
    stored = learner.as_dict()
    validate(stored, learner_schema())
    learner = AreaLearner.from_dict(stored, DEAD, 1800)
    learner.add_sample(_sample(600, 20.99))
    learner.add_sample(_sample(2 * DEAD, 20.99))
    assert learner.overshoot.value == pytest.approx(0.2)
    assert learner.last_overshoot["expected_peak"] == pytest.approx(21.19)
    assert learner.last_overshoot["error_k"] == pytest.approx(-0.2)
    copy = AreaLearner.from_dict(learner.as_dict(), DEAD, 1800)
    assert copy.as_dict() == learner.as_dict()


@pytest.mark.parametrize(
    "mean,rate,expected", [(0.16, 0.39, 0.16), (0.71, 2, 0.3), (0.5, 0.1, DEAD / 36000)]
)
def test_legacy_migration_uses_conservative_bounded_estimate(mean, rate, expected):
    old = {
        "overshoot": {"value": mean, "count": 10},
        "overshoot_rate": {"value": rate, "count": 20},
        "dead_time": {"value": DEAD, "count": 5},
    }
    validate(old, learner_schema())
    learner = AreaLearner.from_dict(old, 1800, 1800)
    assert learner.expected_overshoot(2) == pytest.approx(expected)
    assert learner.overshoot.count == 10
    assert learner.overshoot_rate == Ewma(rate, 20)
    # New-format learning above the migration cap survives every later restart.
    learner.overshoot.value = 0.6
    copy = AreaLearner.from_dict(learner.as_dict(), 1800, 1800)
    assert copy.expected_overshoot(2) == 0.6


@pytest.mark.parametrize(
    "disturbance",
    [
        {"window_open": True},
        {"draft": True},
        {"excluded": True},
        {"pipe_active": True},
        {"pv_kw": 1.0},
    ],
)
@pytest.mark.parametrize("temp", [20.98, None])
def test_disturbed_event_is_discarded_even_on_missing_temperature(disturbance, temp):
    learner = AreaLearner.create(DEAD, 1800)
    learner.on_switch(0, 20.79, False, 2)
    sample = replace(_sample(600, temp), **disturbance)
    learner.add_sample(sample)
    assert learner.track_off is None
    learner.add_sample(_sample(2 * DEAD, 20.5))
    assert learner.overshoot.count == learner.overshoot_rate.count == 0
    assert learner.last_overshoot is None


@pytest.mark.parametrize(
    "elapsed,rise,discard", [(900, 5, True), (600, 6, True), (901, 5, False), (900, 4.9, False)]
)
def test_shower_rh_jump_boundaries(elapsed, rise, discard):
    learner = AreaLearner.create(DEAD, 1800)
    learner.add_sample(_sample(0, humidity=50))
    learner.on_switch(60, 20.79, False, 2)
    learner.add_sample(_sample(elapsed, None, humidity=50 + rise))
    assert (learner.track_off is None) == discard
    assert learner.overshoot.count == 0


@pytest.mark.parametrize(
    "pv,coefficient,factor,discard",
    [
        (1, 0.1, 1, True),
        (0.29, 1, 1, False),
        (1, 0.01, 1, False),
        (1, 0.1, 0, False),
        (0.5, 0.1, 1, True),
    ],
)
def test_sun_requires_both_pv_and_learned_effect(pv, coefficient, factor, discard):
    learner = AreaLearner.create(DEAD, 1800)
    learner.model.theta[2] = coefficient
    learner.on_switch(0, 20.79, False, 2)
    learner.add_sample(replace(_sample(600, sun_factor=factor), pv_kw=pv))
    assert (learner.track_off is None) == discard


def test_disturbance_on_switch_event_cannot_finish_or_start_a_peak():
    learner = AreaLearner.create(DEAD, 1800)
    learner.on_switch(0, 20.79, False, 2)
    learner.add_sample(_sample(600, 20.98))
    sample = _sample(1200, 20.79, window_open=True)
    learner.on_switch(1200, 20.79, True, 0, sample=sample)
    assert learner.overshoot.count == 0
    learner.on_switch(1300, 20.79, False, 2, sample=sample)
    assert learner.track_off is None


def test_clean_zero_peak_is_learned_on_restart_without_waiting_for_a_drop():
    learner = AreaLearner.create(DEAD, 1800)
    learner.on_switch(0, 20.79, False, 2)
    learner.add_sample(_sample(600))
    learner.on_switch(DEAD, 20.79, True, 0)
    assert learner.overshoot.count == 1
    assert learner.overshoot.value == pytest.approx(0.15)


def test_new_rise_at_switch_on_censors_unfinished_peak():
    learner = AreaLearner.create(DEAD, 1800)
    learner.on_switch(0, 20.79, False, 2)
    learner.add_sample(_sample(600, 20.80))
    learner.on_switch(DEAD, 20.98, True, 0)
    assert learner.overshoot.count == 0
    assert learner.track_off is None


def test_negative_legacy_rate_cannot_create_a_negative_ceiling():
    learner = AreaLearner.from_dict({"overshoot_rate": {"value": -1.0, "count": 5}}, DEAD, 1800)
    assert learner.overshoot.value == learner.expected_overshoot(2) == 0
