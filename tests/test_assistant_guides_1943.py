"""Issue #1943 steps 2, 3 and 5: Home Assistant's assistant finds settings by part of their name, explains how to set
up each feature, reads room and schedule settings right, and checks the entity settings the health sweep misses.

Occupant view: someone asks Home Assistant's assistant "How do I configure a fireplace in Climate Advisor?". The
assistant calls ``climate_advisor__explain_setting`` with "fireplace" and gets the fireplace guide: what it does, what
it needs and the steps in order, each with its settings' own label and help text (one source: the forms). Asked about a
room's target offset, it gets each room's value, not "not set". Asked whether the setup is right, it also hears that the
fireplace signal or a room sensor is gone (``check_setup`` only: no dashboard banner, no notification).

The guards here fail CI when a new setting, service or entity belongs to no guide, or a new entity setting is checked
by nobody: each failure says what to add, and where.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from custom_components.climate_advisor import assistant_helper as ah
from custom_components.climate_advisor import entity_health, room_steering, room_targets, rooms

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "custom_components" / "climate_advisor"
STRINGS = json.loads((PKG / "strings.json").read_text(encoding="utf-8"))
SERVICES = set(yaml.safe_load((PKG / "services.yaml").read_text(encoding="utf-8")))
ENTITIES = {f"{platform}.{key}" for platform, body in STRINGS["entity"].items() for key in body}
HELPER = "custom_components/climate_advisor/assistant_helper.py"


def _flatten(node: object, prefix: str, out: dict[str, str]) -> dict[str, str]:
    if isinstance(node, dict):
        for k, v in node.items():
            _flatten(v, f"{prefix}.{k}" if prefix else k, out)
    elif isinstance(node, str):
        out[prefix] = node
    return out


TEXTS = _flatten(STRINGS, "component.climate_advisor", {})
SETTINGS = set(ah.all_setting_keys(TEXTS))
FIREPLACE_DOC = "docs/configuration-options.md#fireplace-or-wood-stove-issue-1545"


def _slug(heading: str) -> str:
    """GitHub's heading anchor: lower case, punctuation dropped, spaces to hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def _anchors(path: str) -> set[str]:
    text = (ROOT / path).read_text(encoding="utf-8")
    return {_slug(m.group(1)) for m in re.finditer(r"^#{2,4} (.+)$", text, flags=re.M)}


def _form_keys(*steps: str) -> set[str]:
    return {key for step in steps for key in STRINGS["options"]["step"][step]["data"]}


# --------------------------------------------------------------------------------------------------------------------
# Step 2: partial names, form controls, room and schedule values
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("control", ["manage", "room_manage", "delete_room", "delete_schedule"])
def test_form_controls_are_not_listed_as_settings(control):
    assert control in ah.SETTING_EXCLUSIONS and ah.SETTING_EXCLUSIONS[control].strip()
    assert control not in SETTINGS
    assert all(item["setting"] != control for item in ah.list_settings(TEXTS))
    assert ah.find_setting(control, TEXTS) is None


def test_part_of_a_name_finds_the_settings():
    assert ah.search_settings("debounce", TEXTS)[:2] == ["sensor_debounce_seconds", "welcome_home_debounce_seconds"]
    assert ah.resolve_query("debounce", TEXTS) == ah.Resolved(
        "matches", ("sensor_debounce_seconds", "welcome_home_debounce_seconds")
    )
    # one match: that setting is explained straight away
    assert ah.resolve_query("offset", TEXTS) == ah.Resolved("setting", ("room_target_offset",))
    assert ah.resolve_query("no_such_setting", TEXTS).kind == "none"
    assert ah.resolve_query("", TEXTS) == ah.Resolved("none")


def test_a_label_in_the_users_language_is_searched_too():
    texts = {**TEXTS, f"{ah.DOMAIN_PREFIX}options.step.sensors.data.fireplace_entity": "Kaminsignal"}
    assert ah.search_settings("kaminsig", texts) == ["fireplace_entity"]


def test_every_room_and_schedule_form_field_has_a_stored_reader():
    room_keys = _form_keys("rooms_add", "rooms_edit") - set(ah.SETTING_EXCLUSIONS)
    assert room_keys == set(ah.ROOM_FIELD_VALUES), (
        f"Rooms form fields with no reader: {sorted(room_keys - set(ah.ROOM_FIELD_VALUES))}. Add each to "
        f"ROOM_FIELD_VALUES in {HELPER}, reading the stored room as the Rooms form does."
    )
    schedule_keys = _form_keys("scheduler_edit") - set(ah.SETTING_EXCLUSIONS)
    assert schedule_keys == set(ah.SCHEDULE_FIELDS), f"add the new TOU schedule field to SCHEDULE_FIELDS in {HELPER}"
    period_keys = _form_keys("comfort_periods_edit") - set(ah.SETTING_EXCLUSIONS)
    assert period_keys == set(ah.PERIOD_FIELD_VALUES), f"add the new field to PERIOD_FIELD_VALUES in {HELPER}"


def _room(name: str, sensor: str, **answers: object) -> dict:
    """A room stored the way the Rooms form stores it (its own field builders)."""
    room = rooms.build_room(None, name, sensor)
    room.update(
        room_targets.target_fields(
            offset_f=answers.get("offset_f", 0.0),
            in_use_entity=answers.get("in_use"),
            priority=answers.get("priority"),
            balance=answers.get("balance", True),
            balance_entity=answers.get("balance_entity"),
        )
    )
    room.update(
        room_steering.steering_fields(
            drives=str(answers.get("drives", "none")),
            when=str(answers.get("when", "always")),
            schedule_start=answers.get("start"),
            schedule_end=answers.get("end"),
            occupancy_entity=answers.get("in_use"),
        )
    )
    room.update(rooms.fireplace_fields(bool(answers.get("fireplace"))))
    return room


def test_room_settings_are_read_per_room_from_the_stored_rooms():
    den = _room(
        "Den",
        "sensor.den",
        offset_f=-3.6,
        priority="high",
        in_use="binary_sensor.den_motion",
        balance=False,
        balance_entity="input_boolean.den",
        drives="heat",
        when="schedule",
        start="21:00:00",
        end="06:00:00",
        fireplace=True,
    )
    office = _room("Office", "sensor.office")
    config = {"temp_unit": "celsius", "rooms": [den, office]}
    expected = {
        "room_name": {"Den": "Den", "Office": "Office"},
        "room_sensor": {"Den": "sensor.den", "Office": "sensor.office"},
        "room_target_offset": {"Den": -2.0, "Office": 0.0},
        "room_priority": {"Den": "high", "Office": "normal"},
        "room_in_use": {"Den": "binary_sensor.den_motion", "Office": None},
        "room_balance": {"Den": False, "Office": True},
        "room_balance_entity": {"Den": "input_boolean.den", "Office": None},
        "room_drives": {"Den": "heat", "Office": "none"},
        "room_when": {"Den": "schedule", "Office": None},
        "room_schedule_start": {"Den": "21:00:00", "Office": None},
        "room_schedule_end": {"Den": "06:00:00", "Office": None},
        "room_fireplace": {"Den": True, "Office": False},
    }
    assert set(expected) == set(ah.ROOM_FIELD_VALUES)
    for key, values in expected.items():
        out = ah.explain_setting(key, TEXTS, config)
        assert out["current_value"] == values, key
        assert out["current_value_note"] == "one value per room" and "room" in out["stored_per"]
    assert ah.explain_setting("room_target_offset", TEXTS, config)["current_unit"] == "celsius"
    none = ah.explain_setting("room_sensor", TEXTS, {})
    assert none["current_value"] == "not set" and "this zone has none" in none["current_value_note"]


def test_schedule_settings_are_read_per_schedule():
    config = {
        "schedules": [
            {"id": "a", "name": "Peak", "days": ["mon", "tue"], "start": "16:00:00", "end": "21:00:00"},
            {"id": "b", "name": "Peak", "days": ["sat"], "start": "17:00:00", "end": "20:00:00"},
        ]
    }
    assert ah.explain_setting("days", TEXTS, config)["current_value"] == {"Peak": ["mon", "tue"], "Peak (2)": ["sat"]}
    assert ah.explain_setting("start", TEXTS, config)["current_value"]["Peak"] == "16:00:00"
    assert ah.explain_setting("condition_entity", TEXTS, config)["current_value"] == {"Peak": None, "Peak (2)": None}
    assert "this zone has none" in ah.explain_setting("name", TEXTS, {})["current_value_note"]


# --------------------------------------------------------------------------------------------------------------------
# Step 3: feature guides
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "feature"),
    [
        ("fireplace", "fireplace"),
        ("How do I configure a fireplace in Climate Advisor?", "fireplace"),
        ("firepalce", "fireplace"),
        ("wood stove", "fireplace"),
        ("rooms", "rooms"),
        ("room steering", "room_steering"),
        ("whole-house fan", "whole_house_fan"),
        ("hvac fan", "hvac_fan"),
        ("ventilator", "ventilator"),
        ("ERV", "ventilator"),
        ("time of use", "time_of_use"),
        ("bedroom sensor", "bedroom_sensor"),
        ("two thermostats", "two_thermostats"),
        ("blower balancing", "blower_balancing"),
        ("rooms card", "rooms_card"),
        ("humid air", "humid_air_guard"),
        ("air quality", "outdoor_air"),
        ("main sensor", "main_sensor_away"),
        ("observe only", "automation_switch"),
        ("notifications", "notifications"),
        ("AI investigator", "ai_investigator"),
        ("What's my Climate Advisor plan for today?", "day_plan"),
    ],
)
def test_a_question_about_a_feature_finds_its_guide(question, feature):
    found = ah.resolve_query(question, TEXTS)
    assert found.kind == "feature" and found.items[0] == feature, found


def test_a_setting_named_exactly_wins_over_a_guide():
    label = STRINGS["options"]["step"]["sensors"]["data"]["fireplace_entity"]
    assert ah.resolve_query(label, TEXTS) == ah.Resolved("setting", ("fireplace_entity",))


def test_the_fireplace_guide_gives_the_steps_with_the_forms_own_words():
    label = "Signal that the fire burns (test label)"
    texts = {**TEXTS, f"{ah.DOMAIN_PREFIX}options.step.sensors.data.fireplace_entity": label}
    den = _room("Den", "sensor.den", fireplace=True)
    out = ah.guide_answer("fireplace", texts, [("Home", {"fireplace_entity": "switch.fire", "rooms": [den]})])
    assert out["feature"] == "fireplace" and out["what_it_does"] and out["you_need"]
    first = out["steps"][0]
    assert first["settings"][0] == {
        "setting": "fireplace_entity",
        "label": label,  # the form's label: one source for the words
        "help": STRINGS["options"]["step"]["sensors"]["data_description"]["fireplace_entity"],
    }
    assert "Sensors & Fan" in first["where_to_change"]
    keys = [s["setting"] for step in out["steps"] for s in step.get("settings", [])]
    assert keys[:2] == ["fireplace_entity", "fireplace_room_sensor"] and "room_fireplace" in keys
    rooms_step = next(step for step in out["steps"] if "room_fireplace" in [s["setting"] for s in step["settings"]])
    assert rooms_step["where_to_change"].endswith("> Rooms")
    (zone,) = out["zones"]
    assert zone["current_values"]["fireplace_entity"] == "switch.fire"
    assert zone["current_values"]["room_fireplace"] == {"Den": True}
    assert out["doc"] == ah.REPO_URL + FIREPLACE_DOC


def test_the_fireplace_settings_link_the_fireplace_section():
    """The plan's doc fix: fireplace settings linked "Sensors & Fan", not the fireplace section."""
    for key in ("fireplace_entity", "fireplace_room_sensor", "fireplace_heat_hold", "room_fireplace"):
        assert ah.explain_setting(key, TEXTS)["doc"] == ah.REPO_URL + FIREPLACE_DOC, key
    assert ah.explain_setting("fireplace_entity", TEXTS)["part_of_features"][0]["feature"] == "fireplace"
    assert ah.explain_setting("comfort_heat", TEXTS)["doc"].endswith("#temperature-setpoints")


def test_a_guide_names_its_entities_services_and_their_ids():
    ids = {"Home": {"select.heat_source": "select.home_heat_source"}}
    out = ah.guide_answer("two_thermostats", TEXTS, [("Home", {})], ids)
    (entity,) = out["entities"]
    assert entity == {
        "name": STRINGS["entity"]["select"]["heat_source"]["name"],
        "kind": "select",
        "entity_id": {"Home": "select.home_heat_source"},
    }
    card = ah.guide_answer("rooms_card", TEXTS)
    assert card["services"][0]["service"] == "climate_advisor.get_rooms" and card["services"][0]["description"]
    assert "zones" not in card  # no settings, no values
    room_entities = ah.guide_answer("rooms", TEXTS)["entities"]
    assert all("{room}" not in e["name"] for e in room_entities)


def test_whole_house_fan_guide_says_a_helper_works_and_what_the_recommended_sensor_is_for():
    """Issues #1940/#1941: "how do I set up a whole-house fan?" tells that an on/off helper can be the fan, and that the
    Whole-house fan recommended sensor lets your own automation run a fan Climate Advisor cannot switch."""
    notes = " ".join(step.note for step in ah.FEATURE_GUIDES["whole_house_fan"].steps)
    assert "on/off helper" in notes
    assert "Whole-house fan recommended" in notes and "own automation" in notes
    assert "Automation switch off" in notes


def test_radiant_overshoot_guide_says_what_it_needs_and_how_own_automations_follow_it():
    """Issue #1956 (v1.0.69/70): "how do I set up radiant overshoot control?" says it needs radiators or underfloor
    heating, shows the Heating system setting next to it, and that the lowered value and ``coast_adjusted`` let your
    own automation follow it."""
    guide = ah.FEATURE_GUIDES["prediction_engines"]
    assert ah.find_guides("radiant overshoot control") == ["prediction_engines"]
    assert any("radiators, underfloor or Single room heater" in need for need in guide.needs)
    order = [key for s in guide.steps for key in s.settings]
    assert order.index("heating_system") == order.index("emitter_overshoot_control") - 1
    step = next(s for s in guide.steps if "emitter_overshoot_control" in s.settings)
    assert "coast_adjusted" in step.note and "own automation" in step.note
    assert "Automation switch off" in step.note and "bedtime" in step.note
    answer = ah.guide_answer("prediction_engines", TEXTS, [("Home", {"heating_system": "radiators"})])
    assert answer["zones"][0]["current_values"]["emitter_overshoot_control"] is False
    assert answer["zones"][0]["current_values"]["heating_system"] == "radiators"


def test_fireplace_and_awake_schedule_guides_tell_what_v1_0_124_changed():
    """v1.0.120 and v1.0.123 (Issues #2055, #1897): "how do I set up the fireplace?" says a room sensor reading 120 °F
    or more is taken as a sensor on the stove, and "how do I set up an awake schedule?" names every warning the
    schedule check gives, also a week with no sleep and a schedule that cannot be read."""
    fire = next(s for s in ah.FEATURE_GUIDES["fireplace"].steps if s.settings == ("fireplace_room_sensor",))
    assert "120 degrees Fahrenheit (49 Celsius)" in fire.note
    assert "on the stove" in fire.note and "another sensor" in fire.note
    notes = " ".join(step.note for step in ah.FEATURE_GUIDES["awake_schedule"].steps)
    assert "no sleep at all" in notes and "cannot be read" in notes
    assert ah.rank_guides("Stop the alerts that the room is getting too hot")[0][0] == "fireplace"


def test_cost_and_fireplace_guides_explain_the_running_hours_and_the_single_very_hot_alert():
    """v1.0.124 (Issues #2066, #1897): the cost guide says why the hours can be unknown, when they start over and what
    the fan's hours are; the fireplace guide says the very hot alert comes once per fire."""
    hours = " ".join(step.note for step in ah.FEATURE_GUIDES["cost_estimate"].steps)
    assert "from zero every night" in hours
    assert "unknown until the thermostat has reported" in hours
    assert "whole-house fan's" in hours and "blower while it neither heats nor cools" in hours
    alerts = next(s for s in ah.FEATURE_GUIDES["fireplace"].steps if "push_fireplace_heat" in s.settings)
    assert "once per fire" in alerts.note
    assert "5 degrees Fahrenheit (3 Celsius)" in alerts.note


def test_guides_explain_a_thermostat_switched_off_by_hand_coming_back_on():
    """v1.0.130 (Issue #2081): the away guide says when a thermostat switched off by hand comes back on and whether it
    then heats or cools; the manual changes guide says switching it off counts as a change."""
    away = " ".join(step.note for step in ah.FEATURE_GUIDES["occupancy"].steps)
    assert "switched off by hand" in away and "after everyone leaves" in away
    assert "heating on a cold day and in cooling on a hot one" in away
    assert "colder outside than inside and the room is nearer its lower limit" in away
    manual = " ".join(step.note for step in ah.FEATURE_GUIDES["manual_changes"].steps)
    assert "Switching the thermostat off counts as a change too" in manual


def test_high_cost_hours_guide_explains_an_unreadable_list_and_skipped_short_periods():
    """v1.0.133 (Issue #891): the guide says which schedule not to pick, that short periods are joined or skipped, and
    where to look when the typed hours are used instead of the sensor's."""
    from datetime import timedelta

    from custom_components.climate_advisor import tou_hours

    notes = " ".join(step.note for step in ah.FEATURE_GUIDES["high_cost_hours"].steps)
    assert "Do not pick a comfort or awake schedule" in notes
    assert tou_hours.JOIN_GAP == tou_hours.MIN_PERIOD == timedelta(minutes=30), "the guide says 30 minutes twice"
    assert "up to 30 minutes apart are joined" in notes and "shorter than 30 minutes is skipped" in notes
    assert "makes the whole list unreadable" in notes and "look at its periods attribute" in notes


def test_cost_and_learning_guides_point_to_the_help_for_a_thermostat_that_does_not_report_heating():
    """v1.0.137 (Issue #1350): without reported runs there is no runtime and nothing is learned; both guides say what
    to ask, and those words find the guide with the example."""
    ask = "how to set up a thermostat that does not report heating"
    for guide_id in ("cost_estimate", "learning"):
        assert ask in " ".join(step.note for step in ah.FEATURE_GUIDES[guide_id].steps), guide_id
    assert ah.resolve_query(ask, TEXTS).items[0] == "heating_feedback"


def test_time_of_use_guide_says_where_the_coming_high_cost_hours_are():
    """v1.0.137 (Issue #2098): describe_zone lists the coming periods; the guide says so, with the same number."""
    notes = " ".join(step.note for step in ah.FEATURE_GUIDES["time_of_use"].steps)
    assert "climate_advisor__describe_zone" in notes and "up to six in the next 7 days" in notes
    llm = (ROOT / "custom_components/climate_advisor/feature_states.py").read_text(encoding="utf-8")
    assert "HIGH_COST_PERIODS_MAX = 6 " in llm, "the guide says six"


def test_occupancy_guide_says_a_restarting_thermostat_waits_for_the_other_one():
    """v1.0.137 (Issue #1985): with two thermostats, Off, restarts past a safe temperature, starts only when needed."""
    notes = " ".join(step.note for step in ah.FEATURE_GUIDES["occupancy"].steps)
    assert "it stays off while the other one can do the job" in notes


def test_every_guide_answer_is_small():
    config = {"rooms": [_room(f"Room {n}", f"sensor.r{n}") for n in range(10)]}
    for guide_id in ah.FEATURE_GUIDES:
        size = len(json.dumps(ah.guide_answer(guide_id, TEXTS, [("Home", config)])))
        assert size < 12_000, (guide_id, size)


# The guard: every setting, service and entity belongs to a guide, or is excluded with a reason.


def _covered(attribute: str) -> set[str]:
    return {item for guide in ah.FEATURE_GUIDES.values() for item in getattr(guide, attribute)}


def test_every_setting_belongs_to_a_feature_guide():
    missing = SETTINGS - _covered("settings") - set(ah.GUIDE_EXCLUDED_SETTINGS)
    assert not missing, (
        f"Settings no assistant guide covers: {sorted(missing)}. Add each to a step of the FEATURE_GUIDES entry for "
        f"its feature in {HELPER} (or a new guide: title, summary, steps, doc, aliases), or to GUIDE_EXCLUDED_SETTINGS "
        "with the reason. The assistant answers 'how do I set up ...' from these guides."
    )


def test_every_service_belongs_to_a_feature_guide():
    missing = SERVICES - _covered("services") - set(ah.GUIDE_EXCLUDED_SERVICES)
    assert not missing, (
        f"Services (services.yaml) no assistant guide covers: {sorted(missing)}. Add each to the services of the "
        f"FEATURE_GUIDES entry for its feature in {HELPER}, or to GUIDE_EXCLUDED_SERVICES with the reason."
    )


def test_every_entity_belongs_to_a_feature_guide():
    missing = ENTITIES - _covered("entities") - set(ah.GUIDE_EXCLUDED_ENTITIES)
    assert not missing, (
        f"Entities (strings.json entity.<platform>.<key>) no assistant guide covers: {sorted(missing)}. Add each as "
        f"'<platform>.<key>' to the entities of the FEATURE_GUIDES entry for its feature in {HELPER}, or to "
        "GUIDE_EXCLUDED_ENTITIES with the reason."
    )


def test_guides_name_only_things_that_exist_and_exclusions_give_reasons():
    for attribute, known, excluded in (
        ("settings", SETTINGS, ah.GUIDE_EXCLUDED_SETTINGS),
        ("services", SERVICES, ah.GUIDE_EXCLUDED_SERVICES),
        ("entities", ENTITIES, ah.GUIDE_EXCLUDED_ENTITIES),
    ):
        stale = _covered(attribute) - known
        assert not stale, f"FEATURE_GUIDES names {attribute} that do not exist: {sorted(stale)}"
        assert not set(excluded) - known, f"stale exclusions: {sorted(set(excluded) - known)}"
        assert not set(excluded) & _covered(attribute), "both in a guide and excluded"
        assert all(reason.strip() for reason in excluded.values())


def test_every_guide_is_well_formed():
    docs = {"README.md": _anchors("README.md"), ah.CONFIG_DOC: _anchors(ah.CONFIG_DOC)}
    fields = ah.form_fields(TEXTS)
    for guide_id, guide in ah.FEATURE_GUIDES.items():
        assert guide_id not in SETTINGS, f"{guide_id}: a guide id must not be a setting key"
        assert guide.title and guide.summary and guide.steps and guide.aliases, guide_id
        assert len(guide.summary) <= ah.GUIDE_SUMMARY_MAX, f"{guide_id}: summary over {ah.GUIDE_SUMMARY_MAX} characters"
        page, _, anchor = guide.doc.partition("#")
        assert page in docs and anchor in docs[page], f"{guide_id}: {guide.doc} is not a section of {page}"
        for n, step in enumerate(guide.steps, 1):
            assert step.settings or step.note, f"{guide_id} step {n}: no settings and no note"
            places = {ah.where_to_change(fields.get(key, []), TEXTS) for key in step.settings}
            assert len(places) <= 1, f"{guide_id} step {n}: its settings are changed in different places {places}"
        assert ah.find_guides(guide.title)[0] == guide_id, f"{guide_id}: its own title finds another guide first"


def test_the_list_offers_the_features():
    assert ah.list_guides()[0] == {"feature": "zone_basics", "title": ah.FEATURE_GUIDES["zone_basics"].title}
    assert len(ah.list_guides()) == len(ah.FEATURE_GUIDES)


# --------------------------------------------------------------------------------------------------------------------
# Step 5: entity settings the health sweep does not watch
# --------------------------------------------------------------------------------------------------------------------

SWEPT = set(entity_health.ENTITY_HEALTH_REGISTRY) | {
    entity_health.DOOR_WINDOW_SENSORS_CONFIG_KEY,
    entity_health.TOU_CONDITION_CONFIG_KEY.rpartition(".")[2],  # each schedule's condition_entity
    entity_health.TOU_HOURS_CONFIG_KEY.rpartition(".")[2],  # Issue #891: where a schedule's hours come from
    "period_entity",  # Issue #2004: entity_health.COMFORT_PERIOD_CONFIG_KEY, each comfort period's schedule
}


def test_every_entity_setting_is_checked_by_someone_or_excluded():
    keys = ah.entity_setting_keys(TEXTS)
    assert {"fireplace_entity", "room_sensor", "room_in_use", "condition_entity"} <= keys  # the scan works
    checked = set(ah.ASSISTANT_ENTITY_CHECKS) | set(ah.ROOM_ENTITY_CHECKS)
    missing = keys - SWEPT - checked - set(ah.ENTITY_CHECK_EXCLUSIONS)
    assert not missing, (
        f"Entity settings nothing checks: {sorted(missing)}. Add each to ASSISTANT_ENTITY_CHECKS (a zone setting) or "
        f"ROOM_ENTITY_CHECKS (a room field, with its ROOM_FIELD_VALUES reader) in {HELPER}, or to "
        "ENTITY_CHECK_EXCLUSIONS with the reason. (entity_health.ENTITY_HEALTH_REGISTRY also raises dashboard "
        "banners and notifications; add there only for that.)"
    )
    assert all(reason.strip() for reason in ah.ENTITY_CHECK_EXCLUSIONS.values())
    assert not set(ah.ENTITY_CHECK_EXCLUSIONS) - keys, "stale exclusions"


def test_the_assistant_checks_stay_out_of_the_health_registry():
    """No banner and no notification: the new checks are the assistant's only, and never duplicate the sweep."""
    checked = set(ah.ASSISTANT_ENTITY_CHECKS) | set(ah.ROOM_ENTITY_CHECKS)
    assert not checked & SWEPT
    assert checked <= ah.entity_setting_keys(TEXTS)
    assert set(ah.ROOM_ENTITY_CHECKS) <= set(ah.ROOM_FIELD_VALUES)
    for rule in [*ah.ASSISTANT_ENTITY_CHECKS.values(), *ah.ROOM_ENTITY_CHECKS.values()]:
        assert rule.importance in ("critical", "degraded", "optional")


def test_missing_and_unavailable_entities_are_reported_with_where_to_change():
    den = _room("Den", "sensor.den", in_use="binary_sensor.gone", balance_entity="input_boolean.den")
    shared = _room("Bedroom", "sensor.bed")
    config = {
        "fireplace_entity": "switch.fire",
        "fireplace_room_sensor": "sensor.fire_room",
        "second_climate_entity": "climate.split",
        "sleep_indoor_temp_entity": "sensor.bed",  # also the Bedroom room's sensor: reported once
        "indoor_humidity_entity": "",  # blank: never reported
        "ai_task_entity": "ai_task.gone",  # AI is off: not reported
        "rooms": [den, shared],
    }
    states = {
        "sensor.fire_room": "21.5",
        "climate.split": "unavailable",
        "sensor.den": "unknown",
        "input_boolean.den": "on",
    }
    found = ah.assistant_entity_problems(config, states.get, TEXTS)
    by_entity = {p["entity_id"]: p for p in found}
    assert set(by_entity) == {"switch.fire", "climate.split", "sensor.bed", "sensor.den", "binary_sensor.gone"}
    fire = by_entity["switch.fire"]
    assert fire["kind"] == "entity" and fire["status"] == "missing" and fire["setting"] == "fireplace_entity"
    assert STRINGS["options"]["step"]["sensors"]["data"]["fireplace_entity"] in fire["problem"]
    assert "Sensors & Fan" in fire["where_to_change"] and fire["what_to_do"]
    assert by_entity["climate.split"]["status"] == "unavailable"
    assert by_entity["sensor.bed"]["setting"] == "sleep_indoor_temp_entity" and "room" not in by_entity["sensor.bed"]
    room = by_entity["sensor.den"]
    assert room["room"] == "Den" and room["setting"] == "room_sensor" and "the room Den" in room["problem"]
    assert room["where_to_change"].endswith("> Rooms")
    assert by_entity["binary_sensor.gone"]["setting"] == "room_in_use"

    with_ai = ah.assistant_entity_problems({**config, "ai_enabled": True}, states.get, TEXTS)
    assert "ai_task.gone" in {p["entity_id"] for p in with_ai}
    assert ah.assistant_entity_problems({}, states.get, TEXTS) == []


# --------------------------------------------------------------------------------------------------------------------
# "What does Climate Advisor do?" and "What have I not configured?" (the README's assistant demo)
# --------------------------------------------------------------------------------------------------------------------


def test_the_overview_is_a_few_short_plain_sentences():
    assert 3 <= len(ah.ABOUT) <= 8
    for sentence in ah.ABOUT:
        assert sentence.endswith(".") and len(sentence) <= 200, sentence


def test_every_optional_feature_is_a_guide():
    """Each optional feature check_setup can list as not set up is a feature guide (its title and summary)."""
    unknown = set(ah.OPTIONAL_FEATURES) - set(ah.FEATURE_GUIDES)
    assert not unknown, f"OPTIONAL_FEATURES names no guide: {sorted(unknown)}; use a FEATURE_GUIDES id"


def test_features_not_set_up_from_the_saved_settings():
    every = ah.features_not_set_up({})
    assert [f["feature"] for f in every] == list(ah.OPTIONAL_FEATURES)
    assert every[0] == {
        "feature": "occupancy",
        "title": ah.FEATURE_GUIDES["occupancy"].title,
        "what_it_adds": ah.FEATURE_GUIDES["occupancy"].summary,
    }
    in_use = {
        "home_toggle_entity": "binary_sensor.home",
        "door_window_sensors": ["binary_sensor.door"],
        "fan_mode": "both",
        "outdoor_air_block_entity": "binary_sensor.smoke",
        "ventilation_outdoor_air_entity": "switch.bypass",
        "fireplace_entity": "switch.fire",
        "rooms": [{"id": "a" * 32, "name": "Den", "sensor": "sensor.den", room_steering.CONF_DRIVES: "heat"}],
        "sleep_indoor_temp_entity": "sensor.bed",
        "second_climate_entity": "climate.split",
        "schedules": [{"name": "Peak", "hours_entity": "schedule.peak"}],
        "awake_schedule_entity": "schedule.awake",
        "comfort_periods": [{"id": "m", "name": "Morning", "entity": "schedule.am", "heat": 71, "cool": 77}],
        "energy_rate": 0.21,
    }
    assert ah.features_not_set_up(in_use) == []
    advice_only = {**in_use, "rooms": [{"id": "a" * 32, "name": "Den", "sensor": "sensor.den"}], "energy_rate": 0}
    left = [
        f["feature"] for f in ah.features_not_set_up({**advice_only, "fan_mode": "hvac_fan", "door_window_sensors": []})
    ]
    assert left == ["doors_windows", "whole_house_fan", "room_steering", "cost_estimate"]
