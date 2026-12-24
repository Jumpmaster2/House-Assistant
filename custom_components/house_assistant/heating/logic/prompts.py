"""Short prompts for the AI. Data is sent as compact JSON to keep costs low."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .ai_schema import PARAMS, VENT_PARAMS, ParamSpec

LANGUAGES = {"de": "German", "en": "English"}

# How the heating type of an area (field "type") behaves.
TYPES_HINT = (
    "Each area has a type: underfloor (the floor stores heat for hours, so rooms cool slowly "
    "and react late), radiator (heats and cools within minutes to an hour, little stored heat) "
    "or other (in between, e.g. wall heating)."
)


@dataclass(frozen=True, slots=True)
class PromptBlock:
    """A standard building block of a system prompt; it can be switched off or reworded."""

    id: str
    text: str


@dataclass(frozen=True, slots=True)
class PromptSpec:
    """System prompt of one AI call: a fixed head and tail around the blocks.

    Head and tail hold the task and the answer format, so they stay fixed and the
    answer keeps matching the schema.
    """

    head: str
    blocks: tuple[PromptBlock, ...]
    tail: str


NIGHTLY = "nightly"
CHECK = "check"
VENT = "ventilation"
MAX_CUSTOM_BLOCKS = 10
MAX_BLOCK_CHARS = 2000
CUSTOM_HEAD = "Additional instructions from the user:"

PROMPTS: dict[str, PromptSpec] = {
    NIGHTLY: PromptSpec(
        head=(
            "You decide once per night whether a heating system is needed today "
            "(from now until the same time tomorrow)."
        ),
        blocks=(
            PromptBlock(
                "rules",
                "Each area has its own on/off circuit; the local controller keeps every area at "
                "its target on heating days. On a no-heating day all circuits stay off except "
                "frost protection and an emergency rule (temperature expected after the lead "
                "time long and clearly below target, without airing).",
            ),
            PromptBlock("types", TYPES_HINT),
            PromptBlock(
                "goal",
                "cool_kph is the learned cooling in K per hour without heating. Goal: every area "
                "at least at its target all day; comfort has priority, but every unnecessary "
                "heating day costs energy. With enough margin the stored heat (rooms, and floors "
                "in particular) often carries a day without heating.",
            ),
            PromptBlock(
                "data",
                "The local rule (theta = forecast maximum below which heating is needed, puffer "
                "= margin above target an area needs now) and the evaluated history (error A = "
                "no heating although too cold, error B = heating although unnecessary; manual = "
                "the day ran under a manual override, its final is not a decision of the system; "
                "on_min = minutes heated by all circuits, over_kh = Kelvin hours above target "
                "after heating, i.e. wasted heat; kwh = heat measured by the heat meter, if "
                "present) are in the data. window_open also covers draft through windows open "
                "in other rooms (draft).",
            ),
            PromptBlock(
                "pipe_heat",
                "pipe_sources are circuits whose pipes pass through this area and lightly warm it. "
                "pipe_source_weights maps each source ID to relative pipe length (default 1). "
                "Gain = pipe_gain_kph * pipe_factor * sum(weight * source_on), without averaging "
                "or capping the sum at 1. pipe_gain_kph applies to one source of weight 1. "
                "This gain is incidental, not heating demand of the target or its puffer; on a "
                "no-heating day sources normally stay off too. Do not rely on current pipe heat "
                "lasting the whole day. pipes_through names the targets warmed by a source.",
            ),
            PromptBlock("learn", "Learn from recent errors."),
            PromptBlock(
                "visit",
                "visit in the data: guests are expected or present. While a visit runs the user "
                "wants the floor of some areas warm and the others a little cooler; such a day "
                "is no error of the rule. Warm-floor areas run continuously for at least one hour before "
                "a planned visit (at least dead time plus reserve ahead), or from activation if "
                "unplanned, even at night. Warmup stops above visit target + 1 K. The first "
                "two visit hours use at least 30 min floor runs per hour, then the configured "
                "duration (default 15); only these pulses pause at night.",
            ),
        ),
        tail=(
            "Answer with: heating_day, confidence 0-100, reason (max 3 short sentences, no "
            "dashes), critical_area (area id or empty)."
        ),
    ),
    CHECK: PromptSpec(
        head=(
            "You tune a local heating controller to use as little heat as possible while every "
            "area stays at its target. You never switch anything; you only propose parameter "
            "values."
        ),
        blocks=(
            PromptBlock("types", TYPES_HINT),
            PromptBlock(
                "controller",
                "Per area the controller switches on when the predicted temperature (after "
                "dead_time_min * lead_factor, using the learned cooling rate) falls below target "
                "- hysteresis_on, and switches off when temperature + expected overshoot * "
                "overshoot_factor reaches target + hysteresis_off. Expected overshoot grows only "
                "up to one learned dead time, then stays at the robust learned overshoot_k "
                "ceiling. A carried peak is forgotten when it stalls, earlier if already "
                "below the switch-on threshold, and always within 4 h. "
                "learned.last_overshoot gives expected_peak and real_peak in C at the last "
                "clean switch-off and error_k = real minus expected (negative means the "
                "controller overestimated residual heat). The local learner corrects this "
                "itself; if negative errors and cold_min persist, consider lowering "
                "overshoot_factor instead of repeatedly toggling hysteresis_on. "
                "Visit warmup and floor pulses run despite open windows, drafts and recovery; "
                "normal thermostat demand follows the usual window rules. Heating pauses after a window "
                "(or a draft through windows open in other rooms) was open window_delay_min and "
                "waits the learned recovery time + recovery_bias_min after closing; the wait "
                "can end early once the room is back at its temperature before airing, but only "
                "after a minimum wait of short_recovery_percent of the mean learned recovery time, "
                "capped by the full recovery time. Once "
                "learned.recovery_model is present, the recovery time follows the airing: "
                "base_min + per_k_min * drop_k + per_kh_min * cold_kh, within 0.25 to 3 times "
                "recovery_min.",
            ),
            PromptBlock(
                "stats",
                "stats are since the last check: cold_min = minutes below target - 0.3 K (not "
                "airing), max_over = highest K above target, over_kh = Kelvin hours more than "
                "0.2 K above target within 4 h after heating (wasted heat), sun_over_kh = part "
                "of over_kh with notable sun, on_per_kh = heating minutes per Kelvin hour of "
                "heating demand (target minus outdoor; lower is more efficient), cycles = "
                "switch-ons, on_min = minutes heating, avg_run_min = average run. window_min = "
                "minutes a window or a draft was open, draft_min = of that only through windows "
                "in other rooms, cross_min = an own window together with windows in other rooms "
                "(cross ventilation), airings = number of openings, rec_min = minutes waiting "
                "for the recovery after closing, rec_cold_min = of that below target - 0.3 K "
                "(both include the minimum wait; cold_min leaves airing and recovery out). heat (if a "
                "heat meter exists) is the measured heat of all circuits between two meter "
                "readings since the last check: kwh, hours and kwh_per_kh = kWh per Kelvin hour "
                "of demand, the best efficiency measure; the meter reports seldom and coarsely, "
                "so trust it over longer spans and the history more than one check.",
            ),
            PromptBlock(
                "airing",
                "airings lists the last airings of an area, oldest first: at = local time of "
                "closing, open_min, kind (own = own window, cross = own window with windows in "
                "other rooms, draft = only windows in other rooms), opening = largest own "
                "opening area (medium window 1), out = mean outdoor temperature, t_before = "
                "room temperature before opening, drop_k = fall at closing, low_k = deepest "
                "fall including the recovery, cold_kh = Kelvin hours below t_before while "
                "open, expected_min = recovery the controller expected, wait_min = its wait "
                "including recovery_bias_min, result (recovered = back within 0.1 K after "
                "back_min; heated = heating came on before; not_back = not back within 4 h; "
                "no_drop = the sensor barely saw the airing) and after_min = minutes from "
                "closing to the result. The controller learns the recovery from these itself; "
                "recovery_bias_min only corrects what stays systematically wrong.",
            ),
            PromptBlock(
                "pipe_heat",
                "pipe.sources lists circuits whose pipes pass through this target and lightly warm "
                "it even with its own circuit off; pipes_through names a source's targets. Sources "
                "have relative pipe lengths in pipe.source_weights (default 1 each). The gain is "
                "gain_kph * factor * sum(weight * source_on), without averaging or capping at 1. "
                "gain_kph applies to one continuously running source of weight 1. Weights remain "
                "configured start values, not independently learned lengths. "
                "learned=false and confidence=0 mean configured gain, not an independently learned "
                "coefficient. A slight target rise while a source runs is expected, not a fault of "
                "the target circuit. pipe_on_min counts minutes with any source on, pipe_over_kh "
                "counts excess above target + 0.2 K then, excluding airing/recovery, including when "
                "only a source heated. High pipe_over_kh without sun: raise pipe_factor or adjust "
                "the target overshoot_factor/hysteresis_off; no rise despite running sources: "
                "lower pipe_factor. Never use pipe_factor as a substitute for sun_factor: distinguish "
                "sun and pipes using sun_over_kh and pipe_on_min; simultaneous gains are not causal "
                "proof. Only propose pipe_factor for areas with pipe.sources.",
            ),
            PromptBlock(
                "comfort",
                "Comfort is a hard limit, not the goal: cold_min must stay near 0, never trade "
                "it for savings. Within that, reduce over_kh and on_per_kh.",
            ),
            PromptBlock(
                "levers",
                "Levers: over_kh high without sun: raise overshoot_factor or lower "
                "hysteresis_off; sun_over_kh high: raise sun_factor; cold_min > 0: raise "
                "lead_factor or lower hysteresis_on; very short avg_run_min with many cycles and "
                "cold_min 0: raise hysteresis_on a little. rec_cold_min high, airings not_back "
                "or still cold when heating came on late: consider lowering recovery_bias_min, but the minimum wait may still apply; airings "
                "heated right after wait_min and over_kh after them: raise recovery_bias_min; "
                "heating paused for short openings that barely cool (drop_k near 0): raise "
                "window_delay_min; long airings that cool a lot before the pause: lower it.",
            ),
            PromptBlock(
                "history",
                "history lists earlier checks, oldest first, each with the stats of its period "
                "and the changes made at its end; judge the effect of a change by the periods "
                "after it and undo a change that cost comfort or saved nothing.",
            ),
            PromptBlock(
                "changes",
                "At most two changes per area; prefer no change when data is thin. Values "
                "outside the limits are clamped.",
            ),
            PromptBlock(
                "visit",
                "visit in the data: while it is active, areas with visit_role warm_floor get a "
                "raised target, continuous warmup before a planned visit (at least 60 min, or "
                "dead time plus reserve if longer), otherwise the first 60 min from activation. "
                "Warmup also runs at night and stops above target + 1 K; it survives restarts "
                "and is not repeated after a completed planned warmup. Hourly floor runs are "
                "at least 30 min for the first two visit hours, then the configured duration "
                "(default 15); pulses pause at night and above their configured cap. "
                "Areas with visit_role reduce get a "
                "lowered target. The user wants this: do not counter it with targets or "
                "parameters, and do not count its extra run time or heat above target as a "
                "mistake.",
            ),
        ),
        tail="Reasons: one short sentence each, no dashes.",
    ),
    VENT: PromptSpec(
        head=(
            "You tune the local ventilation recommendation of a home, separately for every "
            "area. You never open or close anything; you only propose parameter values."
        ),
        blocks=(
            PromptBlock(
                "rules",
                "Compare absolute humidity with reference air. From rh_threshold, recommend "
                "short intense airing if the reference is min_ah_advantage drier and at most "
                "max_reference_excess warmer. Only the immediate learned exchange effect "
                "(without rebound) must achieve min_rh_drop. Humidity stays high until below "
                "rh_threshold - rh_hysteresis. From mould_rh (default 65), always recommend "
                "airing with drier air, regardless of effect or airing_pause_min. Below that "
                "limit, respect airing_pause_min after closing. Airing time uses the learned "
                "exchange rate or a weather table, with airing_time_factor and duration bounds. "
                "airing means an own window is open: continue to the humidity target or until "
                "the suggested time plus 2 minutes in the heating period; summer has no time "
                "limit. close_window explains target reached, time over, harmful reference air "
                "or saving heat below threshold. Cooling keeps min_cooling_advantage, "
                "cooling_margin, cooling_min_temp and the humidity safety check. "
                "Recommendations hold for 10 minutes to avoid flips, except window changes, "
                "loss of drying advantage, blocking or humidity at mould_rh.",
            ),
            PromptBlock(
                "profile",
                "profile is learned from the sensors of each area: typical = usual daily "
                "minimum, mean, maximum, day and night mean of the relative humidity (and mean "
                "ah) in this season over days days; floor_14d = lowest humidity of the last 14 "
                "days, airing included; achievable_now = humidity a usual airing leaves now "
                "once moisture from walls came back; achievable_immediate_now = humidity reached "
                "immediately before rebound, used for min_rh_drop; load_gph = rise of ah per hour with "
                "windows closed; airing.share = part of the difference to the reference air "
                "an airing removes, rebound = part of that coming back within 30 minutes, "
                "rate_per_sqrt_k = learned air exchange per minute and square root of the "
                "temperature difference, rate_cross = the same for cross ventilation (an own "
                "window with windows in other rooms, cross = true in last_airings); draft = "
                "windows in other rooms open now, draft_groups = configured combinations of "
                "them; "
                "windows = number of own windows per size; the exchange rate is per opening "
                "area (small 0.5, medium 1, large 1.6, door 2.5 relative to a medium window); "
                "last_airings = recent airings (min = actual minutes, opening = area open, "
                "suggested_min = airing time "
                "suggested when the window opened, humidity at start, lowest, 30 minutes after "
                "closing). Compare actual and suggested times with the result: residents who "
                "close earlier or air longer show what fits the room.",
            ),
            PromptBlock(
                "ranges",
                "Use each area's configured values and limits in the payload as hard bounds. "
                "rh_threshold must stay within configured - 5 to configured + 2 and never above "
                "mould_rh. mould_rh may only be lowered, never raised above configured, minimum "
                "55. rh_hysteresis must stay within 2..5. A humid room needs more frequent short "
                "airings; high usual humidity or rebound must never justify ignoring it.",
            ),
            PromptBlock(
                "stats",
                "stats are since the last check: minutes observed, humid_min = minutes with "
                "high humidity, mould_min = minutes at mould_rh or more, rh_mean and rh_max, "
                "rec_min = minutes airing was recommended, window_min = minutes an own window "
                "was open, window_rec_min = of that while recommended, cross_min = of that "
                "with windows in other rooms open as well, useless_min = minutes "
                "the window was open although airing brought nothing, heat_window_min = "
                "minutes open while the area was heated, blocked_min = minutes a blocking "
                "entity held back the recommendation, pause_hold_min = minutes held back while the room "
                "settled after airing, flips = changes of the recommendation "
                "(many flips annoy the residents).",
            ),
            PromptBlock(
                "goal",
                "Humidity above rh_threshold must not last long; humidity at mould_rh must "
                "not last longer than one airing when the reference air is drier. Save energy "
                "through short intense airings (colder air means shorter) and the band below "
                "rh_threshold. Keep recommendations few, clear and stable.",
            ),
            PromptBlock(
                "levers",
                "Levers: humid for long or mould_min > 0: lower rh_threshold or "
                "min_ah_advantage, if the profile shows that airing helps; recommendations "
                "that barely lower the humidity: raise min_rh_drop or min_ah_advantage; many "
                "flips: raise rh_hysteresis within 2..5; humidity "
                "back at the threshold soon after airing (high rebound, rh_after_30 high): adjust "
                "airing time or pause only, never suppress the drying recommendation; shorten "
                "the pause for recurring humidity; humidity far below target after airing or heat_window_min "
                "high: lower airing_time_factor or airing_max_minutes; residents regularly airing "
                "shorter or longer than suggested_min: move airing_time_factor towards what "
                "worked; mould_min > 0 or a room with cold walls: lower mould_rh; summer overheating: lower "
                "min_cooling_advantage or cooling_min_temp.",
            ),
            PromptBlock(
                "history",
                "history lists earlier checks, oldest first, each with key stats of its period "
                "and the changes made at its end; judge a change by the periods after it and "
                "undo a change that made things worse.",
            ),
            PromptBlock(
                "changes",
                "At most two changes per area; prefer no change when data is thin (few days "
                "in the profile, short stats). Values outside the limits are clamped.",
            ),
        ),
        tail="Reasons: one short sentence each, no dashes.",
    ),
}


def block_ids(kind: str) -> tuple[str, ...]:
    return tuple(b.id for b in PROMPTS[kind].blocks)


def build_system(kind: str, config: dict[str, Any] | None = None) -> str:
    """System prompt of an AI call from its blocks and the user configuration.

    ``config`` is the stored entry of this call: ``disabled`` (ids of standard blocks
    left out), ``overrides`` (id -> own wording) and ``custom`` (own blocks, each with
    ``text`` and ``enabled``). Without a configuration the standard prompt results.
    """
    spec = PROMPTS[kind]
    config = config or {}
    disabled = set(config.get("disabled") or ())
    overrides = config.get("overrides") or {}
    parts = [spec.head]
    for block in spec.blocks:
        if block.id not in disabled:
            parts.append(str(overrides.get(block.id) or block.text).strip())
    custom = [
        str(c.get("text") or "").strip()
        for c in config.get("custom") or ()
        if isinstance(c, dict) and c.get("enabled", True)
    ]
    text = " ".join(p for p in parts if p)
    if custom := [c for c in custom if c]:
        # own blocks as a list of their own, so they do not run into the answer format
        return "\n".join([text, CUSTOM_HEAD, *(f"- {c}" for c in custom), spec.tail])
    return f"{text} {spec.tail}"


class PromptError(ValueError):
    """Invalid prompt configuration; the message is the error code for the panel."""


def clean_prompts(value: Any) -> dict[str, Any]:
    """Validated prompt configuration of all calls; raises PromptError.

    Unchanged parts are left out: a wording equal to the standard text, empty own
    blocks and calls without any change.
    """
    if not isinstance(value, dict):
        raise PromptError("invalid_value")
    result: dict[str, Any] = {}
    for kind, config in value.items():
        if kind not in PROMPTS or not isinstance(config, dict):
            raise PromptError("invalid_value")
        standard = {b.id: b.text for b in PROMPTS[kind].blocks}
        disabled = config.get("disabled") or []
        overrides = config.get("overrides") or {}
        custom = config.get("custom") or []
        if not isinstance(disabled, list) or not isinstance(overrides, dict):
            raise PromptError("invalid_value")
        if not isinstance(custom, list):
            raise PromptError("invalid_value")
        if any(i not in standard for i in (*disabled, *overrides)):
            raise PromptError("invalid_value")
        clean: dict[str, Any] = {}
        if disabled:
            clean["disabled"] = [i for i in standard if i in disabled]
        texts = {}
        for key, text in overrides.items():
            text = _text(text)
            if text and text != standard[key]:
                texts[key] = text
        if texts:
            clean["overrides"] = texts
        blocks = []
        for item in custom:
            if not isinstance(item, dict):
                raise PromptError("invalid_value")
            if text := _text(item.get("text")):
                blocks.append({"text": text, "enabled": bool(item.get("enabled", True))})
        if len(blocks) > MAX_CUSTOM_BLOCKS:
            raise PromptError("too_many_blocks")
        if blocks:
            clean["custom"] = blocks
        if clean:
            result[kind] = clean
    return result


def _text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise PromptError("invalid_value")
    text = value.strip()
    if len(text) > MAX_BLOCK_CHARS:
        raise PromptError("text_too_long")
    return text


def prompt_defaults() -> dict[str, Any]:
    """Fixed parts and standard blocks of all calls, for the panel."""
    return {
        kind: {
            "head": spec.head,
            "tail": spec.tail,
            "custom_head": CUSTOM_HEAD,
            "blocks": [{"id": b.id, "text": b.text} for b in spec.blocks],
        }
        for kind, spec in PROMPTS.items()
    }


def _lang_hint(language: str) -> str:
    """Language of the free text answers: the Home Assistant language, regional
    variants included (de-CH is German); another code is passed on as it is."""
    code = (language or "en").strip()
    name = LANGUAGES.get(code.split("-")[0].split("_")[0].lower())
    if name is None:
        name = f"the language with the code '{code}'"
    return f" Write all reasons and the summary in {name}."


def nightly_messages(
    payload: dict[str, Any], language: str, prompts: dict[str, Any] | None = None
) -> tuple[str, str]:
    """Return (system, user) for the nightly decision. ``prompts`` is the stored
    prompt configuration of all calls."""
    config = (prompts or {}).get(NIGHTLY)
    return build_system(NIGHTLY, config) + _lang_hint(language), dumps(payload)


def _param_hints(specs: dict[str, ParamSpec]) -> str:
    return dumps({k: f"{p.hint} [{p.unit}]" if p.unit else p.hint for k, p in specs.items()})


def check_messages(
    payload: dict[str, Any], language: str, prompts: dict[str, Any] | None = None
) -> tuple[str, str]:
    """Return (system, user) for the periodic parameter check."""
    config = (prompts or {}).get(CHECK)
    return (
        build_system(CHECK, config) + _lang_hint(language) + " Parameters: " + _param_hints(PARAMS),
        dumps(payload),
    )


def vent_check_messages(
    payload: dict[str, Any], language: str, prompts: dict[str, Any] | None = None
) -> tuple[str, str]:
    """Return (system, user) for the periodic check of the ventilation parameters."""
    config = (prompts or {}).get(VENT)
    return (
        build_system(VENT, config)
        + _lang_hint(language)
        + " Parameters: "
        + _param_hints(VENT_PARAMS),
        dumps(payload),
    )


def dumps(data: Any) -> str:
    """Compact, deterministic JSON."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str)


def r(value: float | None, digits: int = 2) -> float | None:
    """Round for the prompt (fewer tokens)."""
    return None if value is None else round(value, digits)
