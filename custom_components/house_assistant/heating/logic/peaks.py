"""Shared limits for residual heat peaks in the controller and event learner."""

PEAK_PASSED_K = 0.15  # K below the observed maximum: the peak has passed
PEAK_CARRY_MAX_S = 4 * 3600.0  # absolute limit, even while still warming
PEAK_STALL_DEAD_TIMES = 2.0  # allow two dead times for residual heat to arrive
PEAK_STALL_QUIET_DEAD_TIMES = 1.0  # no meaningful new maximum for one dead time
PEAK_STALL_RISE_K = 0.02  # cumulative rise in K; ignore individual 0.01 K sensor jitter


def peak_stalled(now: float, start: float, last_rise: float, dead_time_s: float) -> bool:
    """A peak has had time to arrive and has stopped making meaningful progress."""
    return now - start >= PEAK_STALL_DEAD_TIMES * dead_time_s and peak_quiet(
        now, last_rise, dead_time_s
    )


def peak_quiet(now: float, last_rise: float, dead_time_s: float) -> bool:
    """The maximum has not advanced for a full thermal response time."""
    return now - last_rise >= PEAK_STALL_QUIET_DEAD_TIMES * dead_time_s
