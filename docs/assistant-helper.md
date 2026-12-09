# Home Assistant's assistant helper (Issue #1864)

Tier 2 brief. Code: `custom_components/climate_advisor/llm.py` (the Home Assistant platform) and
`custom_components/climate_advisor/assistant_helper.py` (Home Assistant-free logic). Tests:
`tests/test_assistant_helper_1864.py`, `tests/test_repairs_no_forecast_1864.py`,
`tests/test_submission_check_assistant_1864.py`, `tests_ha/test_assistant_helper_1864.py`.

## Scope

Home Assistant's `llm` integration asks each loaded integration's `llm.py` for tools (`async_get_tools(hass,
llm_context, api_id)`). Climate Advisor answers with three read-only tools. Home Assistant versions without the `llm`
integration never import `llm.py`; the minimum Home Assistant version is unchanged.

| Tool | AI option (API id) | What it returns |
|---|---|---|
| `climate_advisor__check_setup` | "Home Assistant" (`homeassistant`, admin) | Per zone: missing or unavailable entities (`entity_health`), a weather service with no forecast (`forecast_source`), the setup forms' own warnings re-run on the saved settings (`config_flow._setpoint_warnings`, `_whf_setup_findings`, `zone_registry.thermostat_owned_by_other_zone`), a zone that is not running, and open Climate Advisor Repairs notices with their text. Each with what to do. |
| `climate_advisor__explain_setting` | "Home Assistant" (`homeassistant`, admin) | One setting (by key or label): label and help text in Home Assistant's language, `CONFIG_METADATA` description, default, each zone's current value, where to change it, doc link. Without a setting: the list. |
| `climate_advisor__describe_zone` | "Home Assistant" and "Device control" (`assist`) | What the zone does now and why, from `coordinator.data` and the engine's pause/override/grace flags. On `assist`, only zones whose thermostat is exposed to the assistant. |

Tool names and the option each joins are owner decisions (one-way doors, 2026-12-09).

## Data rules

Allowed: setting values, entity ids and friendly names, room names, temperatures, current state. Never: the GitHub
token, any key, secret or password, exact latitude/longitude, log files. One step decides: `is_secret_setting()` (a
key containing token, key, secret, password, latitude or longitude, `REDACTED_CONFIG_KEYS`, or a `sensitive`
CONFIG_METADATA entry) and every answer passes `scrub()`, which removes any secret value from every string.

## Completeness

`assistant_helper.py` lists how `check_setup` covers each repair notice (`REPAIR_COVERAGE`) and each setup form
warning or error (`SETUP_WARNING_COVERAGE`), or why not (`REPAIR_EXCLUSIONS`, `SETUP_WARNING_EXCLUSIONS`,
`SETTING_EXCLUSIONS`). `tests/test_assistant_helper_1864.py` fails when a notice created anywhere in the package, an
error key in `strings.json` or a setting is in neither list, and when a setting has no help text or no doc section.

## Repairs fix steps

A fix step that changes a setting only shows that setting, prefilled and explained; the occupant saves it, through
`config_flow.commit_zone_settings()` (the options screen's own save: entry data, then a "reload needed" notice). Today:
`weather_no_forecast_<entry_id>` (choose another weather service). Notices with no single-setting fix stay text only.

## Anchors

| Topic | Where |
|---|---|
| Platform entry point | `llm.py::async_get_tools` |
| Redaction | `assistant_helper.py::is_secret_setting`, `shown_value`, `redact`, `scrub` |
| Setting explanation | `assistant_helper.py::explain_setting`, `STEP_DOC_SECTIONS` |
| Coverage lists | `assistant_helper.py::REPAIR_COVERAGE`, `SETUP_WARNING_COVERAGE` |
| Fix step | `repairs.py::WeatherNoForecastRepairFlow` |
