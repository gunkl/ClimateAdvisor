"""Plain questions people ask Home Assistant's assistant find the right feature guide (Issue #1943).

Occupant story: "Can it be warmer in the morning?" does not name a feature, so the assistant used to hear "no setting or
feature matching" for most questions like it. explain_setting now compares a question with each guide's names, texts and
example questions, answers with the guide it is clearly about, and otherwise lists the closest ones instead of guessing.
Something Climate Advisor does not do ("play some jazz") gets no feature.

A guide that fails here needs better ``questions`` or ``aliases`` in ``assistant_helper.FEATURE_GUIDES``. Never copy a
question from ASKED into a guide: ASKED measures questions the guides have not seen.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.climate_advisor import assistant_helper as ah
from tools.assistant_coverage import _flatten

ROOT = Path(__file__).resolve().parent.parent
STRINGS = json.loads((ROOT / "custom_components/climate_advisor/strings.json").read_text(encoding="utf-8"))
TEXTS = _flatten(STRINGS, ah.DOMAIN_PREFIX.rstrip("."), {})

# what people ask -> the guide that answers it; none of these is copied into a guide
ASKED: dict[str, tuple[str, ...]] = {
    "zone_basics": (
        "how do I add a second zone for upstairs",
        "what do I need to get climate advisor running",
        "can I change the thermostat a zone uses",
        "switch from fahrenheit to celsius",
    ),
    "single_room_heater": (
        "I heat with a pellet stove in the living room",
        "we only have one gas heater on the wall",
        "can it control an electric heater on a smart plug",
        "no ducts just one heater",
    ),
    "temperatures": (
        "how do I set how warm the house is when we're home",
        "make it colder at night",
        "what is the coldest the house can get",
        "never let the house drop below a certain temperature",
        "change the target temperature for cooling",
        "stop the AC running when it's cold outside",
    ),
    "schedule": (
        "change my bedtime",
        "what time does it think we wake up",
        "set the wake up time to 7",
    ),
    "awake_schedule": (
        "we sleep in on Saturdays",
        "I work night shifts so my sleep times change",
        "different alarm times on weekdays",
        "later bedtime on Fridays and Saturdays",
        "I want it to be cozy already when my alarm rings",
        "preheat the house before we wake up",
    ),
    "day_plan": (
        "why does it say today is a warm day",
        "when should I open the windows today",
        "what's in the morning briefing",
        "change when the daily summary is sent",
    ),
    "occupancy": (
        "tell it when nobody is home",
        "we're going on holiday for two weeks",
        "I have guests staying over",
        "switch the heating off completely when we leave",
        "don't heat an empty house",
        "turn the boiler off while we're on vacation",
    ),
    "doors_windows": (
        "why did the heating stop when I opened the door",
        "stop heating when a window is open",
        "ignore a door that is only open for a minute",
    ),
    "manual_changes": (
        "how long does it respect my change on the thermostat",
        "I turned the thermostat up and it changed it back",
        "how long until it takes over again after I adjust the temperature",
    ),
    "whole_house_fan": (
        "use my attic fan to cool the house in the evening",
        "run the big fan instead of the air conditioner",
        "set up a QuietCool",
    ),
    "hvac_fan": (
        "run the furnace fan every hour",
        "keep air circulating with the thermostat fan",
        "minimum fan time per hour",
    ),
    "humid_air_guard": (
        "don't bring in humid air",
        "too muggy outside to open the windows",
        "dew point limit",
    ),
    "outdoor_air": (
        "keep the windows closed when there's wildfire smoke",
        "pollen is high today",
        "use my air quality sensor",
    ),
    "ventilator": (
        "we have an ERV",
        "tell it about our heat recovery ventilation",
        "when should fresh air ventilation run",
    ),
    "fireplace": (
        "we light a wood stove in the evening",
        "what happens to the heating while the fire is burning",
        "spread heat from the fireplace",
        "the wood stove keeps warning me the room is hot",
    ),
    "rooms": (
        "add a sensor for each bedroom",
        "kids room should be two degrees cooler",
        "the office is always too cold",
        "don't care about the guest room when it's empty",
    ),
    "room_steering": (
        "let the office decide the temperature during the day",
        "control smart vents",
        "make the thermostat follow the nursery at night",
        "which room is in charge of the thermostat",
    ),
    "blower_balancing": (
        "even out hot and cold rooms with the fan",
        "use the blower to mix the air between rooms",
        "when does it test the blower",
        "speed up blower learning",
        "let it try the blower while we are at home",
    ),
    "rooms_card": (
        "which register should I close",
        "put the rooms on my own dashboard",
        "see how each room did over the last day",
    ),
    "schedule_card": (
        "see the whole week in a calendar",
        "add the schedule to my dashboard",
        "show me what's planned for the next few days",
    ),
    "bedroom_sensor": (
        "use the bedroom temperature while we sleep",
        "the bedroom is too warm at night",
        "sleep by a different sensor",
    ),
    "temperature_sources": (
        "use my own outdoor thermometer",
        "read the indoor temperature from another sensor",
        "the outside temperature is wrong",
    ),
    "main_sensor_away": (
        "my thermostat is in the hallway but I care about the living room",
        "the sensor is in a different room than the thermostat",
        "use an average of several sensors",
    ),
    "two_thermostats": (
        "I have a heat pump and a gas boiler",
        "use the furnace only as a backup",
        "the heat pump went offline what happens",
        "wait longer before the backup starts",
        "choose which system heats the house",
        "only start the backup if it gets cold",
    ),
    "comfort_periods": (
        "warmer in the evening while watching tv",
        "cooler during working hours",
        "different temperature on weekends",
        "set temperatures by time of day",
        "keep it warm at lunchtime",
        "follow my home assistant schedule for temperatures",
        "preheat before my comfort period begins",
    ),
    "time_of_use": (
        "electricity is expensive from 4 to 9 pm",
        "cool the house before the peak rate starts",
        "stop heating during expensive hours",
        "how much can it preheat before peak",
        "lower the temperature during high cost hours",
        "PG&E time of use plan",
    ),
    "notifications": (
        "stop sending me so many messages",
        "get an alert on my phone",
        "email me the briefing",
        "which notices can I turn off",
    ),
    "automation_switch": (
        "let it only watch and not touch the thermostat",
        "why is it not doing anything",
        "pause climate advisor for today",
        "what did it do last",
    ),
    "learning": (
        "how long until it knows my house",
        "start the learning over",
        "what are the suggestions based on",
        "has it finished learning",
    ),
    "prediction_engines": (
        "which prediction model should I use",
        "my radiators keep heating after they turn off",
        "the underfloor heating overshoots",
        "the house gets too hot after the boiler stops",
    ),
    "heating_demand": (
        "how hard should my boiler run right now",
        "send a percentage to my heat pump",
        "what water temperature should I use",
        "tell it how much power the boiler is giving",
    ),
    "heating_feedback": (
        "climate advisor never sees my heat pump heating",
        "my mitsubishi only shows heat mode and not if the compressor is on",
        "convert compressor hz to percent",
    ),
    "comfort_tuning": (
        "it switches between heating and cooling too often",
        "save more money at the cost of comfort",
        "let it drift a little past the comfort range",
        "dry the air when it's sticky inside",
    ),
    "cost_estimate": (
        "how much am I spending on heating per day",
        "enter my price per kWh",
        "daily cost",
    ),
    "ai_investigator": (
        "get an AI report on what happened last night",
        "limit how many AI requests it makes",
        "which AI provider does it use",
    ),
    "github": (
        "send a bug report",
        "report something to the developer",
        "where do I put my github token",
    ),
    "troubleshooting": (
        "something is wrong how do I find out what",
        "get the logs for a bug",
        "it stopped working",
    ),
}
UNRELATED = (
    "what is the capital of France",
    "play some jazz in the kitchen",
    "turn on the living room lights",
    "add milk to the shopping list",
    "when does the bus leave",
    "who won the football game last night",
    "set a timer for ten minutes",
    "is the garage door locked",
    "what's on television tonight",
    "how tall is mount everest",
    "start the robot vacuum",
    "did the mail arrive",
    "call my mother",
    "water the garden at six",
    "how do I reset my wifi router",
    "is the dishwasher done",
    "charge the car tonight",
    "translate hello into spanish",
    "read me the news",
    "how many calories in an egg",
    "open the garage",
    "show the front door camera",
    "remind me to take my medicine",
    "book a table for two",
    "what is the meaning of life",
    "is my washing machine finished",
    "dim the lights at sunset",
    "find my phone",
    "arm the alarm system",
    "how do I bake bread",
)
# arriving, coming home, linked rooms, heating off while away -> the guides that answer it; not copied into a guide
ARRIVALS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("How do I tell it when we'll be home?", ("occupancy",)),
    ("Why is the bedroom colder tonight?", ("what_comes_first", "rooms")),
    ("We land at 6 tonight, can the house be warm by then?", ("occupancy",)),
    ("I'll be back around 5, how do I let the heating know?", ("occupancy",)),
    ("Can I tell it what time we're expected home?", ("occupancy",)),
    ("Our flight is late, how do I change when we arrive?", ("occupancy",)),
    ("Heat the house before we get back from our trip", ("occupancy",)),
    ("What if we get home later than planned?", ("occupancy",)),
    ("What does it do when the first person gets home?", ("occupancy",)),
    ("We come home while electricity is expensive, will it warm up?", ("time_of_use", "occupancy")),
    ("Does the bedroom get ready too when we are due back?", ("linked_zones", "occupancy")),
    ("Which room gets heat first?", ("linked_zones",)),
    ("Can the kitchen heater take turns with the main one?", ("linked_zones",)),
    ("Can I switch the boiler off completely when nobody is home?", ("occupancy",)),
    ("Is it safe to leave the heating off while we're gone?", ("occupancy", "temperatures")),
    ("Will the backup heater start if heating is off while we're away?", ("occupancy", "two_thermostats")),
    ("Why is the living room warmer than usual tonight?", ("what_comes_first", "rooms")),
)
_ASKED = [(question, guide) for guide, questions in ASKED.items() for question in questions]


def _finds(question: str, guide_id: str) -> bool:
    """The question gets the guide itself, or one setting the guide sets up."""
    found = ah.resolve_query(question, TEXTS)
    if found.kind == "setting":
        return found.items[0] in ah.FEATURE_GUIDES[guide_id].settings
    return found.kind == "feature" and found.items[0] == guide_id


def _offers(question: str, guide_id: str) -> bool:
    found = ah.resolve_query(question, TEXTS)
    return _finds(question, guide_id) or guide_id in (*found.items, *found.closest)


@pytest.mark.parametrize("guide_id", sorted(ah.FEATURE_GUIDES))
def test_every_guide_has_example_questions_that_find_it_first(guide_id):
    questions = ah.FEATURE_GUIDES[guide_id].questions
    assert len(set(questions)) >= 3, (
        f"{guide_id}: give it at least 3 `questions` in FEATURE_GUIDES, as someone at home would ask them "
        "(not the feature's name)"
    )
    names = {a.casefold() for a in (ah.FEATURE_GUIDES[guide_id].title, *ah.FEATURE_GUIDES[guide_id].aliases)}
    assert not names & {q.casefold().rstrip("?") for q in questions}, f"{guide_id}: a name is not a question"
    lost = {q: ah.resolve_query(q, TEXTS) for q in questions if not _finds(q, guide_id)}
    assert not lost, f"{guide_id}: these questions find something else first; reword them or add an alias: {lost}"


def test_questions_the_guides_have_not_seen_find_their_guide():
    seen = {q.casefold().rstrip("?") for g in ah.FEATURE_GUIDES.values() for q in g.questions}
    assert not seen & {q.casefold() for q, _g in _ASKED}, "ASKED must stay unseen: reword the guide's question"
    first = [q for q, g in _ASKED if _finds(q, g)]
    lost = [(q, g) for q, g in _ASKED if not _offers(q, g)]
    assert len(first) >= 0.7 * len(_ASKED), f"only {len(first)} of {len(_ASKED)} find their guide first"
    assert len(lost) <= 0.1 * len(_ASKED), f"not even offered as a closest feature: {lost}"


def test_arrivals_in_everyday_words_find_their_guide():
    lost = [q for q, guides in ARRIVALS if not any(_offers(q, g) for g in guides)]
    assert not lost, f"not even offered: {lost}"
    first = [q for q, guides in ARRIVALS if any(_finds(q, g) for g in guides)]
    assert len(first) >= 0.8 * len(ARRIVALS), f"only {len(first)} of {len(ARRIVALS)} find their guide first"
    assert _finds("How do I tell it when we'll be home?", "occupancy")
    assert _finds("Why is the bedroom colder tonight?", "what_comes_first")


# v1.0.115 refresh: things the release lets people ask that used to find nothing, or another guide first.
# Never copy these into a guide's questions.
RELEASE_115_ASKED = (
    ("Can I leave the house unheated while nobody is home?", "occupancy"),
    ("Cancel the arrival", "occupancy"),
    ("What is the highest the house can get?", "temperatures"),
    ("Go back to comfort when I get home during the expensive hours", "time_of_use"),
)


@pytest.mark.parametrize(("question", "guide_id"), RELEASE_115_ASKED)
def test_release_115_questions_find_their_guide_first(question, guide_id):
    seen = {q.casefold().rstrip("?") for g in ah.FEATURE_GUIDES.values() for q in g.questions}
    assert question.casefold().rstrip("?") not in seen, "keep this question unseen: reword the guide's question"
    assert _finds(question, guide_id), ah.resolve_query(question, TEXTS)


# v1.0.124 refresh: the running hours and the monthly cost (Issue #2066). Never copy these into a guide's questions.
RELEASE_124_ASKED = (
    ("Why does the heating runtime show unknown?", "cost_estimate"),
    ("How long has the air conditioner been running today?", "cost_estimate"),
    ("What does the fan runtime count?", "cost_estimate"),
    ("How do I track my heating cost each month?", "cost_estimate"),
)


@pytest.mark.parametrize(("question", "guide_id"), RELEASE_124_ASKED)
def test_release_124_questions_find_their_guide_first(question, guide_id):
    seen = {q.casefold().rstrip("?") for g in ah.FEATURE_GUIDES.values() for q in g.questions}
    assert question.casefold().rstrip("?") not in seen, "keep this question unseen: reword the guide's question"
    assert _finds(question, guide_id), ah.resolve_query(question, TEXTS)


# v1.0.130 refresh: a thermostat switched off by hand comes back on (Issue #2081), and the stove alerts (Issues #1897,
# #2072). Never copy these into a guide's questions.
RELEASE_130_ASKED = (
    ("Why did the thermostat come back in cooling in winter while we were away?", "occupancy"),
    ("Is the heating ready when nobody is home in winter?", "occupancy"),
    ("I turned the thermostat off and it came back on", "manual_changes"),
    ("Why do the heat alerts use another sensor?", "fireplace"),
    ("How often does the very hot alert come?", "fireplace"),
)


@pytest.mark.parametrize(("question", "guide_id"), RELEASE_130_ASKED)
def test_release_130_questions_find_their_guide_first(question, guide_id):
    seen = {q.casefold().rstrip("?") for g in ah.FEATURE_GUIDES.values() for q in g.questions}
    assert question.casefold().rstrip("?") not in seen, "keep this question unseen: reword the guide's question"
    assert _finds(question, guide_id), ah.resolve_query(question, TEXTS)


# v1.0.133 refresh: high-cost hours from a sensor, a helper or a price source (Issue #891), and a schedule for certain
# months only (Issue #2085). Never copy these into a guide's questions.
RELEASE_133_ASKED = (
    ("Skip the peak hours on holidays", "high_cost_hours"),
    ("Get my peak hours from a sensor", "high_cost_hours"),
    ("Can it work with day-ahead prices?", "high_cost_hours"),
    ("What does the periods attribute look like?", "high_cost_hours"),
    ("Why does it use the typed hours instead of my sensor?", "high_cost_hours"),
    ("What happens when the price sensor is unavailable?", "high_cost_hours"),
    ("Why is a short price peak ignored?", "high_cost_hours"),
    ("TOU only in winter months", "time_of_use"),
    ("My peak rates are only from June to September", "time_of_use"),
)


@pytest.mark.parametrize(("question", "guide_id"), RELEASE_133_ASKED)
def test_release_133_questions_find_their_guide_first(question, guide_id):
    seen = {q.casefold().rstrip("?") for g in ah.FEATURE_GUIDES.values() for q in g.questions}
    assert question.casefold().rstrip("?") not in seen, "keep this question unseen: reword the guide's question"
    assert _finds(question, guide_id), ah.resolve_query(question, TEXTS)


# v1.0.137: off with a restart and its warning triangle (Issue #1985), and a heat pump that does not report heating
# (Issue #1350). Never copy these into a guide's questions.
RELEASE_137_ASKED = (
    ("Turn the heat pump really off while we are away but start it if it gets too cold", "occupancy"),
    ("My heat pump keeps starting and stopping while nobody is home", "occupancy"),
    ("What is the warning triangle on the thermostat card?", "occupancy"),
    ("Off when away, restart past a safe temperature", "occupancy"),
    ("What happens if Wi-Fi goes down while the heating is off?", "occupancy"),
    ("My heat pump only says heat, never heating or idle", "heating_feedback"),
)


@pytest.mark.parametrize(("question", "guide_id"), RELEASE_137_ASKED)
def test_release_137_questions_find_their_guide_first(question, guide_id):
    seen = {q.casefold().rstrip("?") for g in ah.FEATURE_GUIDES.values() for q in g.questions}
    assert question.casefold().rstrip("?") not in seen, "keep this question unseen: reword the guide's question"
    assert _finds(question, guide_id), ah.resolve_query(question, TEXTS)


@pytest.mark.parametrize(
    ("question", "guide_id"),
    [
        ("Why is the heat pump off when it is cold and we are out?", "occupancy"),
        ("Why has it not learned how fast my heat pump heats?", "heating_feedback"),
    ],
)
def test_release_137_vaguer_questions_are_offered_their_guide(question, guide_id):
    assert _offers(question, guide_id), ah.resolve_query(question, TEXTS)


def test_the_away_guide_explains_the_warning_triangle_and_the_restart():
    notes = " ".join(step.note for step in ah.FEATURE_GUIDES["occupancy"].steps)
    assert "warning triangle" in notes
    assert "off again" in notes


# v1.0.137 refresh: the off choices' protection and short runs (Issue #1985), a heat pump next to a furnace, and the
# coming high-cost hours (Issue #2098). Never copy these into a guide's questions.
RELEASE_137_REFRESH_ASKED = (
    ("Why does Climate Advisor say my home isn't protected?", "occupancy"),
    ("Can I turn the AC off while we're at work?", "occupancy"),
    ("Short cycling of the heat pump when nobody is home", "occupancy"),
    ("I have a heat pump and a furnace", "two_thermostats"),
    ("When is electricity expensive tomorrow?", "time_of_use"),
    ("When does the next peak period start?", "time_of_use"),
)


@pytest.mark.parametrize(("question", "guide_id"), RELEASE_137_REFRESH_ASKED)
def test_release_137_refresh_questions_find_their_guide_first(question, guide_id):
    seen = {q.casefold().rstrip("?") for g in ah.FEATURE_GUIDES.values() for q in g.questions}
    assert question.casefold().rstrip("?") not in seen, "keep this question unseen: reword the guide's question"
    assert _finds(question, guide_id), ah.resolve_query(question, TEXTS)


# v1.0.140 refresh: the delay after leaving and the chart's restart lines (Issue #1985). Never copy these into a guide's
# questions.
RELEASE_140_REFRESH_ASKED = (
    ("Wait longer before it switches to away when we go out", "occupancy"),
    ("It switches to away too soon", "occupancy"),
    ("Don't turn the heat down for short errands", "occupancy"),
    ("How soon after leaving does the thermostat turn off?", "occupancy"),
    ("What does Restarts below mean on the chart?", "occupancy"),
)


@pytest.mark.parametrize(("question", "guide_id"), RELEASE_140_REFRESH_ASKED)
def test_release_140_refresh_questions_find_their_guide_first(question, guide_id):
    seen = {q.casefold().rstrip("?") for g in ah.FEATURE_GUIDES.values() for q in g.questions}
    assert question.casefold().rstrip("?") not in seen, "keep this question unseen: reword the guide's question"
    assert _finds(question, guide_id), ah.resolve_query(question, TEXTS)


def test_the_away_guide_explains_the_wait_and_names_the_restart_lines():
    guide = ah.FEATURE_GUIDES["occupancy"]
    (wait,) = [step.note for step in guide.steps if step.settings == ("away_delay_minutes",)]
    assert "short errand changes nothing" in wait
    assert "next time everyone leaves" in wait
    notes = " ".join(step.note for step in guide.steps)
    chart = json.loads(
        (ROOT / "custom_components/climate_advisor/frontend/i18n/dashboard/en.json").read_text(encoding="utf-8")
    )
    for line in ("restart_low", "restart_high"):
        assert chart[f"dashboard.chart.ds.{line}"] in notes


def test_the_wake_up_time_guide_says_an_awake_schedule_sets_it():
    """'Why can't I change the wake-up time?' finds the wake-up time guide; it must say why it cannot be set."""
    notes = " ".join(step.note for step in ah.FEATURE_GUIDES["schedule"].steps)
    assert "Awake schedule" in notes
    assert "cannot be set" in notes


@pytest.mark.parametrize("question", ["When does my flight land?", "When will my package arrive?", "Is anyone home?"])
def test_an_arrival_that_is_not_the_household_coming_home_gets_no_feature(question):
    assert ah.resolve_query(question, TEXTS).kind == "none"


def test_coming_back_on_is_not_coming_home():
    assert "occupancy" not in ah.resolve_query("When does it come back on?", TEXTS).items


def test_a_question_about_something_else_gets_no_feature():
    answered = {q: found.items for q in UNRELATED if (found := ah.resolve_query(q, TEXTS)).kind != "none"}
    assert len(answered) <= 1, f"Climate Advisor does none of these: {answered}"


def test_a_typo_still_finds_the_guide():
    assert _finds("is there a firepalce setting for when we burn wood", "fireplace")


def test_no_clear_match_lists_the_closest_features_and_says_not_to_guess():
    found = ah.resolve_query("kids room should be two degrees cooler", TEXTS)
    assert found.kind == "none" and "rooms" in found.closest
    answer = ah.no_match_answer("kids room should be two degrees cooler", found.closest)
    assert "Do not guess" in answer["note"]
    assert answer["closest_features"][0]["what_it_does"] and len(answer["closest_features"]) <= ah.ASK_CLOSEST_MAX
    assert answer["features"] == list(ah.FEATURE_GUIDES)
    assert "closest_features" not in ah.no_match_answer("play some jazz", ())


def test_what_comes_first_is_the_order_the_band_is_chosen_in():
    """The guide's order (Vacation, Away, sleep hours, comfort period, comfort) against select_comfort_band."""
    from datetime import datetime

    from custom_components.climate_advisor.classifier import DayClassification
    from custom_components.climate_advisor.comfort_band import select_comfort_band
    from custom_components.climate_advisor.comfort_periods import LIVE_KEY, ComfortPeriod, LivePeriods

    period = ComfortPeriod(id="office", name="Office", entity="schedule.office", heat=71.0, cool=76.0)
    live = LivePeriods((period,), clock=lambda: datetime(2026, 1, 5, 10), on={"schedule.office": True})
    config = {
        "comfort_heat": 68, "comfort_cool": 74, "setback_heat": 60, "setback_cool": 80, "sleep_heat": 64,
        "sleep_cool": 72, "vacation_heat": 55, "vacation_cool": 85, LIVE_KEY: live,
    }  # fmt: skip
    day = DayClassification(
        day_type="cold", trend_direction="stable", trend_magnitude=0, today_high=40, today_low=25, tomorrow_high=40,
        tomorrow_low=25, hvac_mode="heat", pre_condition=False, pre_condition_target=None, windows_recommended=False,
    )  # fmt: skip

    def floor(occupancy: str, asleep: bool) -> float:
        return select_comfort_band(
            day, config, occupancy_mode=occupancy, in_sleep_window=asleep, aggressive_savings=False
        ).floor

    assert floor("vacation", True) == 55 and floor("away", True) == 60, "Vacation and Away before the sleep hours"
    assert floor("home", True) == 64, "the sleep hours before a comfort period"
    assert floor("home", False) == floor("guest", False) == 71, "a comfort period before the normal comfort"
    live.on["schedule.office"] = False
    assert floor("home", False) == 68
    summary = ah.FEATURE_GUIDES["what_comes_first"].summary
    order = [summary.index(w) for w in ("Vacation", "Away", "sleep hours", "comfort period", "normal comfort")]
    assert order == sorted(order)


def test_what_comes_first_says_when_start_early_applies():
    """Issues #2004 / #2008: a running Start early applies in the sleep hours, and never while away or on vacation."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from custom_components.climate_advisor import early_start as es
    from custom_components.climate_advisor.comfort_band import select_comfort_band
    from custom_components.climate_advisor.comfort_periods import EARLY_KEY

    now = datetime(2026, 1, 5, 6, tzinfo=UTC)
    target = es.EarlyTarget(es.SOURCE_WAKE, now + timedelta(minutes=30), 68.0, 74.0)
    start = es.EarlyStart(es.STATE_RUNNING, target, mode=es.MODE_HEAT, start_at=now)
    config = {
        "comfort_heat": 68, "comfort_cool": 74, "setback_heat": 60, "setback_cool": 80, "sleep_heat": 64,
        "sleep_cool": 72, "vacation_heat": 55, "vacation_cool": 85, EARLY_KEY: es.EarlyStarts((start,), lambda: now),
    }  # fmt: skip

    day = SimpleNamespace(day_type="cold", hvac_mode="heat")

    def floor(occupancy: str) -> float:
        return select_comfort_band(
            day,
            config,
            occupancy_mode=occupancy,
            in_sleep_window=True,
            aggressive_savings=False,
            at=now,
        ).floor

    assert [floor(o) for o in ("home", "guest", "away", "vacation")] == [68, 68, 60, 55]
    (note,) = [s.note for s in ah.FEATURE_GUIDES["what_comes_first"].steps if "Start early" in s.note]
    assert "also in the sleep hours" in note and "Never while Away or on Vacation" in note
