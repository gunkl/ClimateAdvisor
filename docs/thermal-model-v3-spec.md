<!-- Nav: ← [05-LEARNING-ENGINE-DESIGN.md](05-LEARNING-ENGINE-DESIGN.md) | → [learning.py](../custom_components/climate_advisor/learning.py) + [coordinator.py](../custom_components/climate_advisor/coordinator.py) | ↔ [08-COMPUTATION-REFERENCE.md](08-COMPUTATION-REFERENCE.md) [Predictor v4](predictor-v4-spec.md) -->

# Thermal Model v3 — Territory Spec (Tier 3)

> **Note (0.9.100, Issue #1762):** the classic dashboard (`frontend/index.html`) named in this document was removed (the file is now only a redirect to the dashboard); the dashboard is `new_dashboard.html` + `nd_*.js` (+ `chart_v2.js`). References to `index.html` below describe how the feature was built and tested and are kept as history.

## Anchors

| Question | Short answer (≤2 sentences) | → Full answer |
|---|---|---|
| Is v3 still the model that drives the house (0.9.4)? | Only when it is the zone's PRIMARY prediction engine (Settings -> Prediction engine; the default is v4). v3's learned observations (the learning database, swing, solar phase, vent rates) are always collected and stay the inputs every engine's control model is laid over; its own curve (`_last_predicted_indoor`) and 4 h `pred_archive` are built only while v3 is the primary or comparison engine. With v4 primary the rate decisions read v4's scalars over this model, or blanked "not learned yet" values, never v3's rates. v3's curve follows the same planned-window rule as v4, including tomorrow's planned period (`window_span.py`, `tomorrow_window=`, Issue #1391). | [Prediction Engines Spec](prediction-engines-spec.md), [08 §5b-i](08-COMPUTATION-REFERENCE.md#5b-i-which-prediction-engine-feeds-each-decision-issue-1230-r6b) |
| What triggers a `passive_decay` observation and what does it measure? | Starts when HVAC off, fan off, windows closed, and `\|T_indoor − T_outdoor\| ≥ 3°F`; measures `k_passive` (envelope decay rate, hr⁻¹, always negative). Requires 30 samples minimum (long-window path) or 5 samples (rolling-window path). | [§Observation Types](#observation-types) |
| Is there a gate bridge (`k_vent_window` standing in for `k_passive`)? | No. Removed in Issue #1512: the open-window rate is not the closed-house rate. Physics prediction needs a real closed-house `k_passive` (passive windows). The `k_passive_via_bridge` flag and its plumbing were removed in Issue #1512. | [§Gate Bridge (removed)](#gate-bridge-removed-in-issue-1512) |
| How is a heating or cooling rate (`k_active`) learned? | By the pooled cycle model (Issues #1512, #1516, `cycle_model.fit_cycles`): all recent heating (or cooling) cycles are fitted together with a prior (typical house, or the home's stored rate weighted by its evidence), so the rate, the leak and the coast after the equipment stops are separated. A cycle counts only when the room moved at least three sensor steps; a whole-degree sensor therefore grades `low` and never `high`; old cycles give way only to newer ones (weight halves per 20 newer informative cycles, never with time alone; owner decision 2026-11-11). On a v3-primary zone decisions read `q`; on v4 the fit is shown beside v4's rate. | [§HVAC Types](#hvac-types-hvac_heat-hvac_cool) |
| What are the three rolling-window thresholds and what happens at each? | `THERMAL_ROLLING_MIN_WINDOW_MINUTES` (30 min): earliest commit attempt; `THERMAL_ROLLING_MAX_WINDOW_MINUTES` (240 min): hard cap — commit or abandon regardless of signal; signal check (`THERMAL_ROLLING_MIN_DELTA_T_F = 0.2°F`): required indoor ΔT to commit between the two limits. | [§Rolling Window Constraints](#rolling-window-constraints) |
| How does `compute_k_passive` reject an observation and what codes does it emit? | Five rejection codes: `REJECT_TOO_FEW_SAMPLES`, `REJECT_SMALL_DELTA` (Σδ² = 0), `REJECT_OLS_WRONG_SIGN` (k > 0), `REJECT_OLS_BOUNDS` (k outside [-0.5, -0.001]), `REJECT_OLS_BAD_FIT` (R² < 0.20). Exactly one of `k_passive` or `rejection_code` is non-None in the return tuple. | [§OLS Functions — compute\_k\_passive](#compute_k_passive) |
| What invariant must hold for every committed observation's `k_passive`? | `k_passive < 0` for all envelope modes; `k_solar ≥ 0` for all committed solar observations. A heating/cooling run never carries a `k_passive` (`None`); there is no bridge proxy (Issue #1512). | [§Invariants](#invariants) |
| How does `vent_window_decay`/`vent_fan_decay` commit path choose between 1-param and 2-param OLS? | When solar factor range across samples ≥ 0.30, the 2-param path fires first and — if bounds pass — commits both `k_env` and `k_solar`, bypassing 1-param entirely. If 2-param fails bounds/R², the 1-param path runs as fallback. Identical logic for both vent-split types (shared, regime-agnostic). | [§OLS Functions — compute\_k\_env\_solar](#compute_k_env_solar) |
| What is the EWMA alpha for each confidence grade and which observation types write `k_passive`? | Alpha: high = 0.30, medium = 0.15, low = 0.05. `k_passive` is an aged weighted median (Issue #1512) of `passive` observations (chart_log passive fits, the retired duty-balance fit's old estimates until they age out) plus pre-upgrade legacy values; heat/cool cycles never write it; `vent_window` writes `k_vent_window`; `vent_fan` writes `k_vent_fan`; `solar` writes `k_solar` (subtracting `k_passive`'s conductive contribution first — Issue #587 Defect B). `fan_only`/`k_vent` retired (Issue #587). | [§EWMA Update](#ewma-update-_update_thermal_model_cache) |
| How does `compute_k_passive_endpoint()` fix the old endpoint formula's bias? | The old formula collapsed the window's outdoor readings into one scalar average, assuming outdoor temp was constant — biasing k by 1.3x–1.9x. The new one RK4-forward-integrates against the real per-sample outdoor trace and bisection-root-finds the k that reproduces the observed `T_end`. | [§OLS Functions — compute\_k\_passive\_endpoint](#compute_k_passive_endpoint) |
| How does `compute_k_solar()` avoid crediting conduction as solar gain? | It subtracts `k_passive * delta` (the ordinary conductive contribution) from the observed rate per interval before averaging — mirrors `compute_k_active`'s pattern exactly. Bounded to `[0.0, THERMAL_K_SOLAR_MAX_F_PER_HR]`; rejects with `REJECT_NO_K_PASSIVE` if no `k_passive` is cached yet. | [§OLS Functions — compute\_k\_solar](#compute_k_solar) |
| What changed with Issue #587 (k_vent/fan_only_decay retirement + vent split)? | `k_vent`/`fan_only_decay` retired outright (confirmed dead — never affected a live forecast). `ventilated_decay` split into `vent_window_decay` (windows open, fan/WHF off) and `vent_fan_decay` (windows open, fan/WHF on) via one shared trigger table and one shared commit-evaluation method. | [§k_vent / fan_only_decay retirement](#k_vent--fan_only_decay-retirement-issue-587) |
| How does the dual-estimator framework select between endpoint and block-averaged OLS per overnight window? | Both estimators always run; an 8-row decision table selects based on R²_B and 30% relative agreement. On disagreement, Estimator A (endpoint) wins. On R²_B ≥ 0.50 and agreement, B wins with medium grade (α=0.15). | [§Dual Estimator Framework](#dual-estimator-framework) |
| Where is the solar factor formula defined and what does `phase_offset_h` do? | `_solar_factor(local_hour, phase_offset_h)` shifts the sinusoidal solar input peak by `phase_offset_h` hours. With the default offset=2 the peak falls at local hour 15 (3pm) instead of 13 (1pm). | [§Solar Factor](#solar-factor) |
| How is `solar_phase_offset_h` learned from chart_log? | Daytime passive windows (HVAC off, fan off, windows closed) are scanned for the indoor temperature peak hour. `phase_obs = peak_hour − 13` is accumulated via EWMA (α=0.10), clamped to [0, 4]. | [§Solar Phase Offset Learning](#solar-phase-offset-learning) |
| What is engine visibility and where is it exposed? | `get_engine_status()` returns per-engine `active`, `value`, and (for `k_passive`/`k_solar`) `confidence` fields. Exposed at REST `/api/climate_advisor/engines`, dashboard Debug tab, AI investigator context, and `tools/engine_status.py`. | [§Engine Visibility](#engine-visibility) |
| Why does `k_active_cool` stay `None` despite AC cycling normally? | Two v0.3.50 bugs can cause this: (1) the `"samples": []` key shadow — `_start_hvac_observation` created a `"samples"` key that was always returned instead of `"active_samples"`; (2) startup recovery discarded all HVAC pending obs by reading the wrong key. Both fixed in v0.3.50. Check `--rejections --type hvac_cool` for `n=0` entries with elapsed > 0. | [§Observation Pipeline Failure Modes](#observation-pipeline-failure-modes) |
| What happens to thermal learning while the indoor sensor is unavailable? | `_get_current_sample()` returns `None` (no fake `0.0`); event-driven samples are skipped (DEBUG), and an HVAC session that starts during the outage is not started and records an `indoor_unavailable` rejection (INFO `Thermal HVAC observation not started`). Operational interruption, not a quality failure (Issue #1035). | [Indoor-sensor outage handling](#indoor-sensor-outage-handling-issue-1035) |
| What rejection codes indicate normal operation vs. pipeline failure for HVAC obs types? | Operational (normal): `new_session_started`, `fan_activated`, `hvac_mode_switch`, `indoor_unavailable`, `cycle_gap_restart`, `cycle_thermostat_unavailable`. Quality (worth a look when frequent): `cycle_too_short`, `cycle_signal_below_resolution` (expected on whole-degree sensors), `cycle_excluded_window_fan`, `cycle_setpoint_change`, `ols_bounds`. `hvac_run_too_short`, `hvac_signal_below_resolution`, `no_k_passive` are historical (retired per-run estimator) and only age out of stored history. | [§Known Rejection Patterns](#known-rejection-patterns) |

**Data sources for fitting (Issue #1230 R0, 0.9.1):** the chart_log fits below read `indoor`/`outdoor` per row. Rows written from 0.9.1 also carry `indoor_sensors` (`{entity_id: °F | null}` for every configured indoor sensor, independent of the sleep window; also the way to recover `indoor_primary` between `hvac_action_change` rows) - see [Chart Log Spec](chart-log-spec.md#indoor-sensors-field-issue-1230-r0). What the hourly weather forecast said at each point in time (for scoring forecast error by lead time) is archived by [Forecast Archive Spec](forecast-archive-spec.md), read through `ForecastArchive.get_snapshots()`. No fit in this spec reads either yet; they are R0 data foundations. **Prediction engine v4 (Issue #1230 R1):** a second, separate predictor ([Predictor v4 Spec](predictor-v4-spec.md)) trains on the same chart_log rows (and the forecast archive) and runs in shadow beside this model ([v4 Shadow Spec](v4-shadow-spec.md)). This spec's v3 model (`_build_predicted_indoor_future`, `_pred_archive`, chart `pred_indoor`) remains the ONLY decision model; no code in this spec reads v4, and v4 never writes `LearningState`.

---

## Scope

**Files:**
- `learning.py` — OLS functions (`compute_k_passive`, `compute_k_passive_blocks`, `compute_k_passive_endpoint`, `compute_k_env_solar`, `compute_k_active`, `compute_k_active_single_point`, `compute_k_solar`), RK4 helpers (`_interp_outdoor`, `_integrate_indoor_rk4`), commit routing (`_commit_event_from_dict`), EWMA update (`_update_thermal_model_cache`), confidence grading (`_grade_passive_confidence`), model output (`get_thermal_model`, `record_thermal_observation`), solar phase learning (`update_solar_phase_offset`), engine visibility (`get_engine_status`)
- `coordinator.py` — observation orchestration (`_sample_all_observations`, `_start_hvac_observation`, `_start_decay_observation`, `_end_hvac_active_phase`, `_evaluate_rolling_window`, `_commit_rolling_window_obs`, `_commit_observation_if_sufficient`, `_abandon_observation`, `_commit_observation`, `_evaluate_vent_split_observation`), ODE prediction (`_build_predicted_indoor_future`, `_simulate_indoor_physics`, `_simulate_indoor_physics_v3`), dual-estimator chart_log fit (`_is_solar_hour`, `_select_estimator`, `_extract_passive_windows`, `_passive_endpoint_estimate`, `_run_passive_chart_log_fit`, `_extract_ventilated_windows` (now takes `fan_state` kwarg), `_vent_endpoint_estimate` (renamed from `_ventilated_endpoint_estimate`), `_run_vent_window_chart_log_fit`, `_run_vent_fan_chart_log_fit`, `_run_vent_chart_log_fit_impl`), solar factor (`_solar_factor`), solar phase offset learning (`_estimate_solar_phase_offset`, `_run_solar_phase_chart_log_fit`)
- `cycle_model.py` (pure fit), `cycle_recorder.py` (pure state machine), `cycle_store.py` (`climate_advisor_cycles.json`) — the pooled heating/cooling cycle model (Issues #1512/#1516)

**Issue #587 (k_vent/fan_only_decay retirement + vent split), and the two accompanying calculation-defect fixes, landed together** — see [§k_vent / fan_only_decay retirement](#k_vent--fan_only_decay-retirement-issue-587) for the combined summary. Tracking issues: [#587](https://github.com/gunkl/ClimateAdvisor/issues/587) (structural split), [#851](https://github.com/gunkl/ClimateAdvisor/issues/851) (endpoint estimator time-varying-outdoor bias), [#852](https://github.com/gunkl/ClimateAdvisor/issues/852) (solar_gain conduction attribution). Known-gap follow-ups filed alongside, not fixed in this round: [#853](https://github.com/gunkl/ClimateAdvisor/issues/853) (vent-observation sensor-causality gap), [#854](https://github.com/gunkl/ClimateAdvisor/issues/854) (post-deploy monitoring).

**Line ranges (re-verified against source, 2026-11-07, v0.9.4):**

| Function | File | Start line |
|---|---|---|
| `compute_k_passive` | learning.py | 311 |
| `compute_k_passive_blocks` | learning.py | 409 |
| `_interp_outdoor` | learning.py | 494 |
| `_integrate_indoor_rk4` | learning.py | 515 |
| `compute_k_passive_endpoint` | learning.py | 548 |
| `compute_k_env_solar` | learning.py | 644 |
| `compute_k_active` | learning.py | 720 |
| `compute_k_solar` | learning.py | 779 |
| `compute_k_active_single_point` | learning.py | 841 |
| `record_thermal_observation` (method) | learning.py | 1192 |
| `update_solar_phase_offset` | learning.py | 1338 |
| `get_engine_status` | learning.py | 1389 |
| `get_thermal_model` | learning.py | 1456 |
| `_commit_event_from_dict` | learning.py | 1561 |
| `_start_hvac_observation` | coordinator.py | 11796 |
| `_sample_all_observations` | coordinator.py | 11928 |
| `_evaluate_vent_split_observation` | coordinator.py | 12240 |
| `_is_solar_hour` | coordinator.py | 12315 |
| `_select_estimator` | coordinator.py | 12326 |
| `_extract_passive_windows` | coordinator.py | 12403 |
| `_extract_ventilated_windows` (`fan_state` kwarg) | coordinator.py | 12615 |
| `_passive_endpoint_estimate` | coordinator.py | 12474 |
| `_vent_endpoint_estimate` (renamed from `_ventilated_endpoint_estimate`) | coordinator.py | 12689 |
| `_run_passive_chart_log_fit` | coordinator.py | 12507 |
| `_run_vent_window_chart_log_fit` | coordinator.py | 12727 |
| `_run_vent_fan_chart_log_fit` | coordinator.py | 12731 |
| `_run_vent_chart_log_fit_impl` | coordinator.py | 12735 |
| `_run_solar_phase_chart_log_fit` | coordinator.py | 12868 |
| `_start_decay_observation` | coordinator.py | 13112 |
| `_end_hvac_active_phase` | coordinator.py | 13134 |
| `_commit_observation` | coordinator.py | 13272 |
| `_abandon_observation` | coordinator.py | 13308 |
| `_commit_observation_if_sufficient` | coordinator.py | 13486 |
| `_evaluate_rolling_window` | coordinator.py | 13519 |
| `_commit_rolling_window_obs` | coordinator.py | 13590 |
| `_simulate_indoor_physics` | coordinator.py | 16674 |
| `_estimate_solar_phase_offset` | coordinator.py | 16757 |
| `_simulate_indoor_physics_v3` | coordinator.py | 16923 |
| `_build_predicted_indoor_future` | coordinator.py | 17369 |
| `_solar_factor` | coordinator.py | 16736 |

Line numbers shifted substantially from the pre-#587 table (coordinator.py grew ~2000 lines across this and other intervening changes) — re-verify with grep rather than trusting a cached line number if this table goes stale again.

**Out of scope for this spec:** suggestion generation, weather bias, daily record lifecycle, automation engine, briefing text.

---

## Sleep-window sensor swap exclusion (Issue #895)

Issue #895 added an optional `sleep_indoor_temp_entity` config field: while the sleep
schedule is active, comfort-facing indoor-temp consumers (chart, compliance tracking,
automation decisions) read a second, bedroom-area sensor instead of the primary sensor
(`indoor_temp.py::resolve_indoor_temp_with_provenance()`, see
`docs/08-COMPUTATION-REFERENCE.md`'s "Bug C" for the full mechanism).

**Every observation-sampling function in this spec's Scope table above deliberately
excludes itself from that swap and always reads the primary sensor**, via
`self._get_indoor_temp_with_provenance().primary_value` rather than
`self._get_indoor_temp()`/`.value`. This is not an oversight or a gap to close — the
thermal model characterizes the *whole house's* envelope (`k_passive`, `k_active_heat/cool`,
`k_vent`, `k_solar`), one physical structure with one set of decay/gain physics. The
bedroom sensor is a comfort proxy for a single zone at night, not a valid stand-in for
the house's thermal behavior; feeding it into the OLS regression — even for an
observation that runs entirely within one sleep window — would fit the model against
the wrong physical quantity, not just risk a mid-observation splice at the
`sleep_time`/`wake_time` boundary.

Enforced structurally, not by convention: `tests/test_thermal_observations.py`'s
`TestThermalSamplingNeverUsesSleepSensor` is a registry-driven AST test (mirroring
`tests/test_executor_offload.py`'s `_BLOCKING_METHODS` pattern) that fails CI if any
function in its `_THERMAL_INDOOR_TEMP_CALL_SITES` registry — currently
`_get_current_sample`, `_start_hvac_observation` (via `_get_current_sample` since #1035), `_sample_all_observations`,
`_end_hvac_active_phase` — ever reads the swap-aware `.value`/`_get_indoor_temp()`
instead of `.primary_value`. Add a new function to that registry (and this note) if a
future observation type gains its own indoor-temp read site outside the four listed
here.

`_get_current_sample(elapsed_minutes)` returns `dict | None` (Issue #1035). It reads
`.primary_value` for indoor and `_get_outdoor_temp()` for outdoor and returns `None` when
either is unreadable; the former `0.0` sentinel (which thermal learning would have fit
as a real temperature) is gone. Every caller must skip, never append, on `None`:

| Caller | Behaviour when the sample is `None` |
|---|---|
| `_start_hvac_observation` | The observation is not created. INFO `Thermal HVAC observation not started [zone=... type=... reason=indoor_unavailable ...]` plus a structured `indoor_unavailable` rejection (see below). |
| Event-driven HVAC sample in `_async_thermostat_changed` | Skipped; DEBUG `Event-driven HVAC sample skipped: type=... reason=indoor_unavailable`; `last_event_sample_time` is not advanced so the next thermostat event retries. |
| `_sample_all_observations` (5-min tick, both sampling sites) | `continue` — the observation keeps its existing samples. |
| `_end_hvac_active_phase` | The closing sample is not appended; the phase still ends. |

### Thermostat recalibration exclusion (Issue #1676)

While the thermostat recalibrates after a furnace high-limit trip (its reading 6-7 °F high for up to ~40 min), every learning input reads `coordinator._learning_indoor_f()`, which returns None: the samples are handled exactly as an indoor outage below (skipped, a session is not started). At the start of an episode the open coast windows are dropped and the cycle recorder records a gap. See [Bug E](08-COMPUTATION-REFERENCE.md#bug-e--thermostat-recalibration-after-a-furnace-high-limit-trip-issue-1676).

### Learning exclusion (Issue #1545)

One resolver, `coordinator.learning_exclusion(now)`, returns the reasons thermal learning is excluded: `paused` (the zone's Thermal learning switch is off, or was turned back on less than one hour ago), `learning_off` (the Enable Learning option is off) and `recal` (the #1676 thermostat recalibration above). Every learning path asks it. With `paused` or `learning_off` the v3 observations, swing and coast samples, the cycle recorder (cycles it records carry `CYCLE_FLAG_EXCLUDED`, rejected as `cycle_excluded_learning`; a cycle open when the pause starts is cut with `cut="learning_excluded"`, not as a thermostat outage) and all fits (passive, vent, solar-phase, cycle refits) are skipped; the stored model keeps predicting. The chart_log fits read the log with marked rows blanked, so a window ends at one; the AC-duty solar-phase fit skips any day holding a marked row. Not covered by a v4 equivalent (v3-only learning): the solar-phase fit and `k_solar`, and the passive / vent-window / vent-fan chart_log fits.

### Indoor-sensor outage handling (Issue #1035)

Occupant outcome: while the indoor sensor is down, the house is not taught a wrong
heat-up or cool-down rate from fake `0.0°F` readings (which previously could pass the
`compute_k_active` bounds with a value about 28% low and then drive pre-conditioning and
predictions). The outage itself is announced once per episode by the indoor-sensor
failure visibility feature (Issue #1033); this section covers only what learning does.

A heating/cooling session that **starts** during an outage has no valid `start_indoor_f`,
so it is not started and not learned. The skip is recorded through
`ClimateAdvisorCoordinator._append_rejection(obs_type, event)` (the entry-recording tail
split out of `_abandon_observation`, which now calls it too; it records, caps and syncs
the entry only - each caller persists it: `_abandon_observation` fires the save, the async
`_start_hvac_observation` awaits it; behaviour for existing callers is unchanged) with `REJECT_INDOOR_UNAVAILABLE = "indoor_unavailable"`
(`const.py`). The entry is persisted and capped like any other rejection, counted by
`_build_learning_health` (the code is in its `all_reason_codes` list), treated as an
operational interruption (not a signal-quality failure) by `ai_skills_context.py`'s
`_OPERATIONAL_CODES`, and shown in the dashboard as "Indoor sensor was unavailable"
(`REASON_LABELS` in `index.html`). Its structured event carries `n_samples=0`,
`delta_t_f=0.0`, `elapsed_minutes=0`.

Known consequences (accepted, not defects):

- A session that begins during an outage is not learned, even if the sensor returns a
  minute later. The next session's `Thermal HVAC observation started` INFO line is the
  resume signal.
- `_hvac_active` is derived from a pending HVAC observation, so it is `False` for such a
  session. Every consumer ORs it with the live `_is_heating_cooling` reading, and new
  non-HVAC triggers require a non-None indoor reading, so decisions are cushioned.
- The restart-time late start (an HVAC run already in progress when HA restarts) is
  skipped if the indoor sensor has not loaded yet; that session is simply not learned.
  When it does run, it learns only from the post-restart part of the run, by design
  (Issue #1437): observations are never persisted, and a fit across the blind gap
  while HA was down is invalid (the thermostat may have stopped and restarted unseen).
- The cycle model's readings (`cycle_recorder.reading`) come from the same band sensor, so no `0.0` is ever fed to a fit


---

**Setpoint offset (Issue #1194 a) never feeds thermal learning.** The remote-sensor outer loop raises the thermostat's
setpoint above the comfort target while the bedroom is cold. Learning keeps reading `primary_value` only, and the
swing (`swing_heat_f` / `swing_cool_f`) is used by the loop READ-ONLY as its hysteresis at the remote sensor
(`AutomationEngine._remote_swing_f()`, default `THERMAL_SWING_DEFAULT_F`). How the swing is learned is unchanged by
#1194 (it is #1234's subject); a swing that mis-measures the thermostat's real hysteresis therefore mis-sizes the loop's
dead-band, which is why #1234 lands first.

## Observation Types

All six types run concurrently in `_pending_observations: dict[str, PendingObservation]`. The dict is keyed by the `OBS_TYPE_*` string constant.

| obs_type | Trigger conditions | Target parameter(s) | Min samples (long-window path) | Can run concurrently with? |
|---|---|---|---|---|
| `hvac_heat` | `hvac_action = "heating"` transitions to active | `k_active_heat` only (pooled cycle model, refitted when the cycle closes; never `k_passive`) | cycle ≥ 3 min with ≥ 3 sensor steps of movement | Nothing HVAC; all passive types commit/abandon on HVAC start |
| `hvac_cool` | `hvac_action = "cooling"` transitions to active | `k_active_cool` only | Same as hvac_heat | Same as hvac_heat |
| `passive_decay` | HVAC off, fan off, windows closed, `\|T_indoor − T_outdoor\| ≥ THERMAL_PASSIVE_MIN_DELTA_F (3.0°F)` | `k_passive` | 30 (`THERMAL_PASSIVE_MIN_SAMPLES`) | `vent_window_decay`, `vent_fan_decay`, `solar_gain` — but mutual exclusion via trigger conditions (windows-closed vs. windows-open) prevents concurrent passive + either vent type |
| `vent_window_decay` | Any door/window sensor open, fan/WHF **off** (`_fan_active == False`), HVAC off, `\|T_indoor − T_outdoor\| ≥ THERMAL_VENTILATED_MIN_DELTA_F (1.0°F)` | `k_vent_window` (and optionally `k_solar` via 2-param path) | 20 (`THERMAL_VENT_MIN_SAMPLES`) | Can coexist with `passive_decay`/`solar_gain`'s parameters conceptually, but its own trigger and `vent_fan_decay`'s are mutually exclusive by fan state |
| `vent_fan_decay` | Any door/window sensor open, fan/WHF **on** (`_fan_active == True`), HVAC off, same delta threshold | `k_vent_fan` (and optionally `k_solar` via the same 2-param path) | 20 (`THERMAL_VENT_MIN_SAMPLES`) | Mutually exclusive with `vent_window_decay` by fan state; a mid-window fan toggle commits the in-progress observation and lets the sibling's trigger pick up the continuation (no discard) |
| `solar_gain` | HVAC off, fan off, windows closed, `T_indoor > T_outdoor`, daytime (local 08:00–18:00, `THERMAL_SOLAR_DAYTIME_START_H` / `END_H`) | `k_solar` (subtracting `k_passive`'s conductive contribution — Issue #587 Defect B) | 20 (`THERMAL_SOLAR_MIN_SAMPLES`) | `passive_decay` may also be running (different parameter) |

**Retired (Issue #587):** `fan_only_decay`/`k_vent` — confirmed dead code (the only live-forecast consumer was called with `ventilation_active=False` hardcoded, so `k_vent` never affected a real prediction). See [§k_vent / fan_only_decay retirement](#k_vent--fan_only_decay-retirement-issue-587).

**Mutual exclusion correction (Issue #587):** Prior to #587, `ventilated_decay` was never actually exclusive of fan influence — "any door/window sensor open" fired regardless of whether the fan/WHF was also running, so windows-open-with-fan-running was silently included in the same `k_vent_window` estimate as windows-open-with-fan-off. The three-way split above (`passive_decay` / `vent_window_decay` / `vent_fan_decay`, keyed on `_sensor_open` × `_fan_active`) is what makes the types *actually* mutually exclusive by trigger condition — each poll cycle, at most one of the three decay types can newly trigger for a given sensor/fan state combination.

**HVAC contamination rule:** When HVAC starts (`_start_hvac_observation()`), all non-HVAC types in `_pending_observations` are committed via `_commit_observation_if_sufficient()` (which commits if `len(samples) >= min_samples`, else abandons). The contamination check fires before the new HVAC observation is started.

---

## Observation Lifecycle

### State Machine

```
(start trigger fires)
        ↓
   status = "monitoring"
        ↓
   samples accumulate via _sample_all_observations()
        ↓
   ┌─── commit condition ────┐    ┌─── abandon condition ───┐
   │ status → "committing"   │    │ popped from dict         │
   │ _commit_observation()   │    │ rejection_log appended   │
   │ → COMMITTED             │    │ → ABANDONED              │
   └─────────────────────────┘    └──────────────────────────┘
```

Terminal states: committed (observation recorded in `thermal_observations`) or abandoned (rejection event logged in `rejection_log`). No re-entry once a type is removed from `_pending_observations`.

### Rolling Decay Types (passive_decay, vent_window_decay, vent_fan_decay, solar_gain)

**Start:** `_start_decay_observation(obs_type)` fires from Section B of `_sample_all_observations()` when trigger conditions are first met. Creates the observation dict with `status="monitoring"`, empty `samples`, and `flags_at_start`.

**Sample accumulation:** Section A of `_sample_all_observations()` iterates all monitoring observations. Each type has a per-type decimation gate:

| Type | Gate constant | Interval |
|---|---|---|
| `passive_decay` | `THERMAL_PASSIVE_SAMPLE_INTERVAL_S` | 5 min |
| `vent_window_decay` | `THERMAL_PASSIVE_SAMPLE_INTERVAL_S` | 5 min |
| `vent_fan_decay` | `THERMAL_PASSIVE_SAMPLE_INTERVAL_S` | 5 min |
| `solar_gain` | `THERMAL_SOLAR_SAMPLE_INTERVAL_S` | 5 min |

`fan_only_decay`'s `THERMAL_FAN_SAMPLE_INTERVAL_S` (2 min) gate is retired along with the type (Issue #587); both vent-split types use the same 5-min gate `ventilated_decay` used.

A sample is appended only when `elapsed_since_last_sample >= interval_s`. Each sample is a dict with `timestamp`, `indoor_temp_f`, `outdoor_temp_f`, `elapsed_minutes`. For `vent_window_decay`/`vent_fan_decay`, `solar_factor` (from `_solar_factor(now.hour)`) is also recorded at collection time. The hard cap per observation is `THERMAL_MAX_OBS_SAMPLES = 200`.

**Commit decision (`_evaluate_rolling_window`):** Called from Section C for each rolling type. Two-threshold logic:

1. `elapsed < THERMAL_ROLLING_MIN_WINDOW_MINUTES (30)` AND signal not sufficient → keep collecting (return `False`)
2. `elapsed >= THERMAL_ROLLING_MIN_WINDOW_MINUTES` AND `signal_sufficient=True` → commit via `_commit_rolling_window_obs()`
3. `elapsed >= THERMAL_ROLLING_MAX_WINDOW_MINUTES (240)` → commit if `len(samples) >= THERMAL_MIN_DECAY_SAMPLES + 1 (= 5)`, else abandon with reason `"max_window_exceeded"`
4. Between min and max, signal not sufficient → log and keep alive (samples trimmed to last 96 if > 96)

**Solar keep-alive guard (vent_window_decay / vent_fan_decay only):** During daytime hours (08:00–18:00), if `sf_range < THERMAL_SOLAR_FACTOR_MIN_RANGE (0.30)`, `_vent_signal_sufficient` is forced to `False`, suppressing early commit even after the 30-min minimum. This prevents a 1-param commit before the 2-param OLS can distinguish `k_env` from `k_solar`. The 240-min hard cap overrides the guard. Identical logic for both vent-split types — implemented once in the shared `_evaluate_vent_split_observation()` method (Issue #587), not duplicated per type.

**Hard cap behavior:** When `elapsed >= THERMAL_ROLLING_MAX_WINDOW_MINUTES`, `_evaluate_rolling_window` commits unconditionally (with `skip_delta_guard=True`) if `len(samples) >= 5`, otherwise abandons with `reason_code="max_window_exceeded"`.

### HVAC Types (hvac_heat, hvac_cool)

*Rewritten for Issues #1512 (furnace coast) and #1516 (cooling runs), then again for the pooled cycle model. The old lifecycle was active → post_heat → stabilization → plateau guard → post-heat OLS. It asked what the room does after the equipment stops, which rejected or mis-fitted furnaces that keep warming the room and AC runs after which the room warms. A per-run off-edge estimator replaced it and was itself retired: poc2 backtests showed a single 5-8 minute run on a whole-degree sensor cannot identify a rate. The model now pools every cycle (see [05-LEARNING-ENGINE-DESIGN.md § Parameter Extraction](05-LEARNING-ENGINE-DESIGN.md#parameter-extraction) and [08-COMPUTATION-REFERENCE.md §5e-vi](08-COMPUTATION-REFERENCE.md) for the full method).*

**What the occupant gets:** a heating and cooling rate that is never worse than the typical-house default, improves with every informative cycle, says how sure it is (`none`/`low`/`medium`/`high`), and does not jump at upgrade.

**Recording (coordinator → `CycleRecorder`):** the thermostat listener feeds on/off edges (a state of `unavailable`/`unknown` is a **gap**, not an off edge), the band-sensor listener feeds every reading with seconds (the entity the band reading uses now: the dedicated sensor, or in `climate_fallback` the thermostat attribute or its finer companion sensor, each through its own listener and recorded only while it is the one in use; Issue #1512 verifier finding 1), the 5-minute tick, window/fan/nat-vent flags, setpoint changes, and startup feeds a restart gap. A cycle closes at the next on edge, off + 45 min, a mode switch, a setpoint change or a gap. A setpoint change keeps the run (finding 3): it ends the run at the change, the action edge within 60 s (or in the same event) being its real end, and nothing after the change is recorded; a run that keeps going continues as a new cycle from the change. Closed cycles go to `CycleStore` (`climate_advisor_cycles.json`, kept by fit weight, not age: past 90 days back from the mode's newest cycle only a weightless cycle leaves, cap 3000 evicting the lowest weight first; Issue #1512 reopened). In-flight state is not persisted (#1437); a cycle cut by a restart is closed with `cut=...` and only its clean pre-gap part is fitted. The pending `hvac_heat`/`hvac_cool` observation is still opened and removed at the edges (`_start_hvac_observation`, `_end_hvac_active_phase`) for swing and settle bookkeeping, but it no longer commits a rate.

**Refit:** each closed cycle is judged alone at once (its rejection reason); the coordinator refits a mode when 3 new eligible cycles wait, when it has nothing learned yet, or 30 minutes after its last refit (the 5-minute tick picks a waiting one up), and once at startup per mode with stored cycles (Issue #1512 verifier finding 7): `cycle_model.fit_cycles(store.cycles(mode), mode, prior_from_cache(cache, mode, now, cycles=pool), now_ts)`. **Since Issue #1722 the refit runs in a worker process**, not in the executor: a pooled fit over every stored cycle is 1.2-1.5 s of GIL-holding Python on x86 and several seconds on a Raspberry Pi 4, which stalls the Home Assistant event loop even in a thread. `CycleRecordingLive._refit` copies the mode's cycles and the cache snapshot (`CycleRecordingLive._prior_snapshot`) out of the store in the executor (`cycle_model.refit_job_payload` -> `{cycles, mode, snap, now_ts}`), runs job `cycle_refit` (`cycle_model.refit_job`: prior from the cache, the other mode's fit as the pooled sensor-lag evidence, then `fit_cycles`) through `_process_job` with the `WORKER_TIMEOUT_CYCLE_REFIT_S` (600 s) timeout, and applies `store.set_weights(result["w_by_id"])` itself afterwards (in the executor, since the store's save holds its lock). The refit holds the cycle lock while it waits, so unload and HA stop cancel it (`CycleRecordingLive.cancel_refit`, which kills the worker) before `CycleRecordingLive.persist` needs that lock; a failed or timed-out worker keeps the previous rates (the cycle task's existing handler) and the next refit redoes it. See [Process Offload Brief](process-offload-brief.md). Then `learning.apply_cycle_fit(mode, result, primary_is_v3)` stores `cycle_fit_heat`/`cycle_fit_cool` (`q`, `sd_q`, `k_p_cycle`, `sd_k`, `coast_area_f`, `tau`, `ne`, `n_cycles`, `er_q`, `grade`, `resolution_f`, `prior_q`, `prior_sd_q`, `ne_w`, `entity`, `t_last`, `t_seen`, `fitted_at`, `applied`, and `held` when the cycles behind the last usable fit left the pool). New eligible cycles (newer than `t_seen`) lower the `keep` share of the evidence carried into the prior (legacy `rate_prior`, held fit): halved per 20 agreeing / 5 contradicting cycles' worth of information (an average cycle counts 1, Issue #1512 reopened), never with time alone (owner decision 2026-11-11). A thermostat `fan` in a heat/cool mode on a thermostat known to report heating/cooling is the blower alone: no `hvac_heat`/`hvac_cool` observation, no session (see [05 §blower](05-LEARNING-ENGINE-DESIGN.md#blower-around-the-cycle-issue-1512-reopened)). On a v3-primary zone (`prediction_engines.primary_id(config) == "v3"`) it also writes `q` into `k_active_heat`/`k_active_cool` (a held fit keeps its q until new cycles displace it, never snapping back and never fading with time); it never touches `k_passive` nor `observation_count_heat/cool`. Details: [05 §the cycle model](05-LEARNING-ENGINE-DESIGN.md#the-cycle-model-issues-1512-1516).

**Why a cycle is rejected (persisted with its values):**

| Condition | Reject code |
|---|---|
| ran < 3 min | `cycle_too_short` |
| readings moved < 3 resolution steps in `[on, off + 3 min]` | `cycle_signal_below_resolution` |
| fan running or paused (or nat-vent) during the cycle; or a door / window cut (below) that leaves too little of the cycle | `cycle_excluded_window_fan` |
| setpoint changed and the run before the change was too short | `cycle_setpoint_change` |
| no off edge and no usable run part | `cycle_no_off_edge` |
| recorded on an earlier sensor than the pool's current one | `cycle_sensor_swap` |
| a restart cut it | `cycle_gap_restart` |
| thermostat unavailable during it | `cycle_thermostat_unavailable` |
| fit outside `THERMAL_K_ACTIVE_*` bounds | `ols_bounds` |

**Door / window openings (#1775):** openings add up over the cycle's window (on edge to the end of the 45-minute coast). While the total open time is under `THERMAL_CYCLE_DOOR_IGNORE_S` (120 s, fixed, not an option) they are ignored and the cycle is judged as if no door had opened. When an opening takes the total to 120 s, the cycle is cut where that opening started: everything before is kept and judged as a normal cycle (it may still fail `cycle_too_short` and the other rules), nothing after is used. A cut during the run leaves no off edge and no coast; a cut in the coast tail shortens the tail. The cut is made in `cycle_model._prepare` from the stored flag stamps (internal `cut = "door_open"`, also shown in rejection records; nothing new is stored, so old cycle files with window flags are treated the same way). Fan and nat-vent flags still exclude the whole cycle, but only when they fall before the cut: a fan or nat-vent flag after the cut is dropped with the rest of the cut-off part (accepted: nothing after the cut is used). A cut that leaves too little is reported as `cycle_excluded_window_fan`, and a rejection record shows the kept minutes and `cut = door_open`. An earlier stored restart / unavailable / setpoint cut keeps its own cut and reason. The recorder's sample thinning keeps every flag-change stamp, so open spans stay exact.

**`k_passive` for decisions** is the closed-house `k_passive` (passive chart_log fits plus the aged prior). The cycle model's own leak `k_p_cycle` is a diagnostic only and never drives a decision; there is no run-edge subtraction of `k_passive` any more.

**Retired (final design):** `learning.compute_hvac_run_rate` / `record_hvac_run` (per-run run-edge estimator), `hvac_rate_fit.fit_duty_balance` / `record_duty_balance_fit` / `_run_duty_balance_chart_log_fit` (duty-balance fit; failed on real data), `_closed_house_rate`. Their stored observations (`method: "run_edge"`, `"duty_balance"`) stay and age out through `aged_rates` (no wipe).

**Closed-house stretches start after the house has settled from HVAC (D5):** `_ventilation_row_states` carries `settling_hvac` — a row that is not itself heating/cooling and sits within `THERMAL_COAST_MAX_S` (the coast tracker's own window) after the last heating/cooling row. `_extract_passive_windows`, `_extract_ventilated_windows` (fan_state False) and the solar-phase extractor treat it as not settled, so a furnace's coast can no longer be mistaken for the house's leak rate.

---

## OLS Functions

### compute_k_passive()

**Signature:** `compute_k_passive(post_samples, pre_samples=None, min_samples=None) -> tuple[float | None, float, str | None]`

**Input:** `post_samples` — list of sample dicts (mandatory; the HVAC-off samples of a passive window). `pre_samples` — optional earlier window processed separately to avoid spurious rates at the boundary (heating/cooling runs no longer pass one, Issue #1512). `min_samples` — overrides the OLS floor (default: `THERMAL_MIN_POST_HEAT_SAMPLES = 4`, kept only as this function's default; rolling-window decay types pass `THERMAL_MIN_DECAY_SAMPLES = 4`).

**Pre-condition:** `total_samples = len(post_samples) + len(pre_samples) >= min_samples + 1`

**Computation:** 1-param OLS forced through origin:
```
k = Σ(rate_i × delta_i) / Σ(delta_i²)
```
where for each consecutive sample pair `(i, i+1)`:
- `rate_i = (T_indoor[i+1] − T_indoor[i]) / dt_hours`
- `delta_i = midpoint(T_indoor) − midpoint(T_outdoor)` over the interval
- `T_indoor` values are first passed through a 3-sample centered moving average (`_smooth_temps`) to reduce 1°F quantisation noise; edge samples are unchanged

Each pre/post window is processed independently. Pairs are built within each window only (no cross-boundary pairs).

**R² formula (forced-through-origin model):**
```
R² = 1 − SS_res / SS_tot
where SS_res = Σ(rate_i − k × delta_i)²
      SS_tot = Σ(rate_i²)
```
R² is clamped to [0.0, ∞).

**Rejection codes (in evaluation order):**

| Code | Condition |
|---|---|
| `REJECT_TOO_FEW_SAMPLES` | `len(rates) < min_samples` after building pairs |
| `REJECT_SMALL_DELTA` | `Σ(delta_i²) == 0` (all indoor/outdoor differentials are zero) |
| `REJECT_OLS_WRONG_SIGN` | `k > 0` (physics requires negative k for passive cooling toward outdoor) |
| `REJECT_OLS_BOUNDS` | `k` outside `[THERMAL_K_PASSIVE_MIN (-0.5), THERMAL_K_PASSIVE_MAX (-0.001)]` |
| `REJECT_OLS_BAD_FIT` | `R² < THERMAL_MIN_R_SQUARED (0.20)` |

**Post-condition:** Returns `(k_passive, r_squared, rejection_code)`. Exactly one of `k_passive` or `rejection_code` is non-None. On success: `k_passive < 0`, `rejection_code = None`. On failure: `k_passive = None`, `rejection_code` is one of the `REJECT_*` constants, `r_squared` is the computed value (may be 0.0 if OLS never ran).

---

### compute_k_passive_blocks()

**Signature:** `compute_k_passive_blocks(window_entries, block_minutes=60, min_blocks=6) -> tuple[float | None, float, str | None]`

**Input:** `window_entries` — list of chart_log entry dicts with fields `ts` (ISO-8601 string), `indoor` (float, °F), `outdoor` (float, °F). These are raw chart_log entries at ~30-minute cadence, not 5-min thermostat samples.

**Purpose:** Block-averaged OLS for k_passive using the nightly chart_log window. Averaging 30-min entries into 60-min blocks reduces quantization noise via CLT: from ±1°F raw to ±0.71°F per block (√(1/2) × 1°F). This produces R² of 0.5–0.8 on clean nights vs. ≈0.02 for raw 5-min consecutive-pair OLS.

**Algorithm:**
1. Compute elapsed minutes per entry from the first entry's `ts`.
2. Group entries into 60-min blocks by `floor(elapsed_min / block_minutes)`. Skip any block with fewer than 2 entries.
3. Per usable block: compute mean `indoor`, mean `outdoor`, mean elapsed_min.
4. If usable blocks < `min_blocks` (6): return `(None, 0.0, REJECT_TOO_FEW_BLOCKS)`.
5. Build synthetic sample dicts `{"indoor_temp_f": ..., "outdoor_temp_f": ..., "elapsed_minutes": ...}` from block means.
6. Call `compute_k_passive(synthetic_samples, min_samples=min_blocks - 1)` and return its result directly.

**Rejection codes:**

| Code | Condition |
|---|---|
| `REJECT_TOO_FEW_BLOCKS` | Usable blocks (≥2 entries each) < `min_blocks` (6) |
| `REJECT_TOO_FEW_SAMPLES` | Delegated from `compute_k_passive` on the synthetic samples |
| `REJECT_OLS_WRONG_SIGN` | Delegated from `compute_k_passive` |
| `REJECT_OLS_BOUNDS` | Delegated from `compute_k_passive` |
| `REJECT_OLS_BAD_FIT` | Delegated from `compute_k_passive` (R² < 0.20) |

**Post-condition:** Same as `compute_k_passive`: `(k_passive, r_squared, rejection_code)`. Exactly one of `k_passive` or `rejection_code` is non-None.

---

### compute_k_passive_endpoint()

*Added Issue #587 (Defect A fix). Replaces the old closed-form endpoint formula in both `_passive_endpoint_estimate` and the shared `_vent_endpoint_estimate`.*

**Signature:** `compute_k_passive_endpoint(window: list[dict], k_min: float, k_max: float) -> float | None`

**Input:** `window` — chart_log window entries (dicts with `ts` ISO-8601 string, `indoor` °F, `outdoor` °F), ordered by time, at least 2 entries. `k_min`/`k_max` — bisection bracket, typically `THERMAL_K_PASSIVE_MIN`/`THERMAL_K_PASSIVE_MAX`.

**Root cause fixed:** The prior closed-form formula (`ratio = (T_end − T_out_avg) / (T_start − T_out_avg); k = ln(ratio) / dt`) collapsed the window's outdoor readings into a single scalar average, assuming outdoor temperature held constant across the whole window. It doesn't — outdoor swings through the day — producing k values 1.3x–1.9x higher in magnitude than the ODE-consistent true rate on real overnight windows (confirmed via independent RK4 numerical integration against the same raw samples).

**Algorithm:**
1. Build a piecewise-linear interpolation of the window's real per-sample outdoor trace (`_interp_outdoor`).
2. Bisection root-find (60 iterations) the k value whose RK4 forward-integration (`_integrate_indoor_rk4`, ≥40 sub-steps, at least 4 per sample interval) of `dT/dt = k*(T − T_out(t))` — starting from `T_start = window[0]["indoor"]` — reproduces `T_end = window[-1]["indoor"]` at `t = dt_hours`.
3. If the residual doesn't change sign across `[k_min, k_max]`, no single-k decay model in the valid range reproduces the observed outcome — returns `None`.

**Key semantics — stays bookend-only on the indoor side:** only `T_start`/`T_end` ever feed the root-find target — no interior indoor samples are read. This preserves #141's original blip-immunity design constraint (a mid-window indoor sensor blip cannot skew the result). Only the *outdoor* series gains full per-sample resolution. On a 2-sample window, piecewise-linear interpolation over 2 points *is* the whole trace, so the result naturally matches the old closed-form answer in that degenerate case — a built-in regression guarantee, not a coincidence.

**Post-condition:** Returns the root-found k (hr⁻¹), or `None` if no root exists in `[k_min, k_max]` — plays the same regime-filter role the old `ratio<=0`/`ratio>=1.0` reject played. Callers (`_passive_endpoint_estimate`, `_vent_endpoint_estimate`) fall back to block-OLS (Estimator B) on `None`, exactly as before.

**Verified accuracy:** 0.02% error (new estimator) vs. 20.7% error (old formula) on a test window with known true k.

---

### compute_k_env_solar()

**Signature:** `compute_k_env_solar(samples, min_samples=4) -> tuple[float | None, float | None, float | None]`

**Input:** `samples` — list of sample dicts with `indoor_temp_f`, `outdoor_temp_f`, `elapsed_minutes`, `solar_factor`. Consecutive pairs are used.

**Pre-condition:** `len(pairs) >= min_samples` (4 by default) AND `sf_range = max(sfs) − min(sfs) >= THERMAL_SOLAR_FACTOR_MIN_RANGE (0.30)`.

**Computation:** 2-param OLS via 2×2 normal equations (no scipy):
```
[x1x1  x1x2] [k_env  ]   [x1y]
[x1x2  x2x2] [k_solar] = [x2y]

where:
  x1 = delta_i = midpoint(T_in − T_out)
  x2 = sf_i = midpoint(solar_factor)
  y  = rate_i = (T_in[i+1] − T_in[i]) / dt_hours
```
Solved as:
```
det = x1x1 * x2x2 − x1x2²
k_env   = (x2x2 * x1y − x1x2 * x2y) / det
k_solar = (x1x1 * x2y − x1x2 * x1y) / det
```

**R² (mean-centered, 2-param):**
```
R² = 1 − Σ(rate_i − k_env×delta_i − k_solar×sf_i)² / Σ(rate_i − mean_rate)²
```

**Fallback conditions (returns `(None, None, None)`):**
- Fewer than `min_samples` pairs
- `sf_range < THERMAL_SOLAR_FACTOR_MIN_RANGE` — insufficient solar variation for 2-param separation (returns without emitting a rejection code; caller falls back to 1-param)
- `abs(det) < 1e-12` — numerical near-singular matrix
- Bounds fail or R² below threshold — rejection handled by caller (`_commit_event_from_dict`) which falls through to 1-param

**Accepted bounds (checked in `_commit_event_from_dict`):**
- `k_env` in `[THERMAL_K_PASSIVE_MIN (-0.5), 0.001]`
- `k_solar` in `[0.0, THERMAL_K_SOLAR_MAX_F_PER_HR (8.0)]`
- `R² >= THERMAL_MIN_R_SQUARED (0.20)`

**Post-condition:** Returns `(k_env, k_solar, r_squared)` on success, or `(None, None, None)` on any failure. Note: does not emit a `REJECT_*` string — the `None` tuple is the failure signal.

---

### compute_k_solar()

*Added Issue #587 (Defect B fix). Used by the `solar_gain` commit branch only — distinct from `compute_k_env_solar()`, which is the 2-param path shared by `vent_window_decay`/`vent_fan_decay`.*

**Signature:** `compute_k_solar(samples: list[dict], k_passive: float) -> tuple[float | None, float]`

**Input:** `samples` — `solar_gain` window samples (`indoor_temp_f`, `outdoor_temp_f`, `elapsed_minutes`), at least 2. `k_passive` — the cached envelope decay rate (from `thermal_model_cache["k_passive"]`) used as the subtrahend; never itself committed as part of this observation.

**Root cause fixed:** The `solar_gain` commit path previously attributed the *entire* observed daytime warming rate to solar gain, with no subtraction of the ordinary conductive contribution already explained by `k_passive * (T_in − T_out)`. The trigger condition never checked flow direction or distinguished radiative gain from ordinary conduction toward a warm outdoor.

**Computation — per-interval subtraction, mirroring `compute_k_active` exactly:**
```
k_solar_i = rate_i - k_passive * delta_i
```
averaged across all intervals, where `rate_i = (T_in[i+1] − T_in[i]) / dt_hours` and `delta_i = midpoint(T_in − T_out)` over the interval — the same pairing convention used throughout this spec's other OLS-adjacent functions.

**Bounds:** Result is clamped to `[0.0, THERMAL_K_SOLAR_MAX_F_PER_HR]`. A negative result (subtraction implying "negative solar gain," i.e. the window was entirely or more-than-entirely explained by conduction) is clamped to `0.0` rather than rejected — this is the mechanism that makes a pure-conduction window correctly report near-zero solar contribution instead of the old formula's full raw rate.

**Post-condition:** Returns `(k_solar, r_squared)`. `k_solar` is `None` when fewer than 2 samples are available or all intervals have non-zero/negative `dt`.

**Caller contract (`_commit_event_from_dict`, `solar_gain` branch):**
1. Reads `self._state.thermal_model_cache.get("k_passive")` — the current best envelope model.
2. If `k_passive is None` (fresh install, no envelope model learned yet), rejects with **`REJECT_NO_K_PASSIVE`** rather than silently falling back to the old raw-rate behavior — committing the raw rate would silently reintroduce the conduction-attribution bug this function exists to prevent.
3. Otherwise calls `compute_k_solar(samples, k_passive)` and commits its result. `obs["k_passive"]` stays `None` in the committed dict (unchanged contract — the subtrahend never leaks into the envelope EWMA, same invariant class as the rule that an HVAC run never carries `k_passive`, Issue #1512).

**Verified accuracy:** a pure-conduction synthetic case that used to report 1.92°F/hr of fake "solar gain" now reports 0.0°F/hr.

**Observability:** an `[Issue #587]`-tagged INFO log line at commit time reports both `k_solar` (new, subtracted) and `raw_mean_rate` (what the old formula would have produced) side by side, for post-deploy monitoring (see [issue #854](https://github.com/gunkl/ClimateAdvisor/issues/854)).

---

## Commit Routing (_commit_event_from_dict)

`_commit_event_from_dict(event, force_grade, obs_type)` selects the commit path based on `obs_type`. Returns `(obs_dict | None, reject_code | None, r_squared | None)`.

| obs_type | Commit path | Cache keys written by `_update_thermal_model_cache` | `hvac_mode` tag in committed obs dict |
|---|---|---|---|
| `passive_decay` | 1-param OLS (`compute_k_passive`) on `event["samples"]`; min `THERMAL_MIN_DECAY_SAMPLES (4)` | `k_passive`, `avg_r_squared_passive`, `observation_count_passive` | `"passive"` |
| `vent_window_decay` | 2-param OLS (`compute_k_env_solar`) attempted first (when `sf_range >= 0.30`); if fails, 1-param (`compute_k_passive`) fallback | `k_vent_window`, `observation_count_vent_window`; `k_solar` additionally when `two_param=True` | `"vent_window"` |
| `vent_fan_decay` | Same commit path as `vent_window_decay` — identical logic, shared via the `_decay_tag_map`/2-param guard widening (Issue #587); the two types differ only in which fan state triggered the observation, not in how the samples are processed once collected | `k_vent_fan`, `observation_count_vent_fan`; `k_solar` additionally when `two_param=True` | `"vent_fan"` |
| `solar_gain` | `compute_k_solar(samples, k_passive)` — subtracts `k_passive`'s conductive contribution per interval before attributing the remainder to solar (Issue #587 Defect B); rejects with `REJECT_NO_K_PASSIVE` if no `k_passive` is cached | `k_solar`, `observation_count_solar` | `"solar"` |
| `hvac_heat` | Retired path. Heating rates come from the pooled cycle model (`cycle_model.fit_cycles` via `LearningEngine.apply_cycle_fit`, Issues #1512/#1516), not `_commit_event_from_dict`; old `method: "run_edge"` / `"duty_balance"` observations stay and age out | `k_active_heat` (ageing weighted median of retained observations; on v3-primary zones the cycle fit's `q` overrides it), `observation_count_heat` (eligible cycles) | `"heat"` |
| `hvac_cool` | Same as `hvac_heat`, `session_mode = "cool"` (Issue #1516) | `k_active_cool`, `observation_count_cool` | `"cool"` |

**Retired (Issue #587):** `fan_only_decay` — 1-param OLS on `event["samples"]`, wrote `k_vent`/`observation_count_fan_only`, tagged `"fan_only"`. Confirmed dead code (its sole live-forecast consumer, `_simulate_indoor_physics_v3`, was always called with `ventilation_active=False` hardcoded) — removed outright, not deprecated. Old persisted `thermal_observations` entries with `hvac_mode == "fan_only"` are inert historical data; the frontend keeps a legacy label entry so old history still renders.

**Removed (Issue #1512):** the HVAC-commit bridge proxy (`k_vent_window` standing in for `k_passive`, old D17/D21/D26) and the single-point fallback after a post-heat OLS (old D19). A run needs a real closed-house `k_passive`, else it is rejected `no_k_passive`; the open-window rate is never a stand-in.

---

## One fit per chart_log window (Issue #1476)

The chart_log fits (`_run_passive_chart_log_fit`, `_run_vent_chart_log_fit_impl`) re-run on the newest window every time a passive stretch ends (heat starts, a window opens, the fan comes on, a restart). The startup backfills run twice (v1 and v2 flags). Every committed fit records its window's first and last chart_log stamps (`window_start`, `window_end`). `record_thermal_observation` refuses a fit of a window already in the list and returns `False`; the callers count only real commits.
- **Match rule:** a fit matches another of the same mode on the window stamps. A row from before #1476 has no stamps, so it matches on the fit itself: same estimator, `k_passive` and `r_squared` to full float precision.
- **Scope:** live decay observations are never matched.

Before #1476 one night could sit in the list 20+ times. On load, `_drop_duplicate_chart_log_fits()` removes the repeats once (it is idempotent):
- It subtracts them from `observation_count_passive`, `observation_count_vent_window` and `observation_count_vent_fan`.
- It rebuilds `k_passive` by replaying the de-duplicated envelope observations, but only when replaying the stored list reproduces the stored `k_passive` within 2% (the list then explains the cache).
- Vent rates keep their stored values; older history outside the list still weighs on them.

Zone 1 (2026-11-08):
- 108 repeats removed;
- `k_passive` went from −0.0152 to −0.0516/h, which agrees with v4's independent −0.0513;
- the Analysis tab's window/fan multipliers went from 9.1× / 9.9× to 2.7× / 2.9×.

## EWMA Update (_update_thermal_model_cache)

Called by `record_thermal_observation()` on every successful commit. Applies one observation to the in-memory `thermal_model_cache` dict.

**Alpha lookup by confidence grade:**

| Grade | Alpha |
|---|---|
| `"high"` | 0.30 |
| `"medium"` | 0.15 |
| `"low"` | 0.05 |
| (unknown) | 0.05 |

**Confidence grade thresholds — `confidence_k_passive`** (counts from `observation_count_passive` + `observation_count_heat` + `observation_count_cool`; `observation_count_vent_window`/`observation_count_vent_fan`/`observation_count_solar` are explicitly excluded — see [§k_vent / fan_only_decay retirement](#k_vent--fan_only_decay-retirement-issue-587) for why the old `observation_count_fan_only` inclusion was dropped rather than replaced):

| Observation count | Grade |
|---|---|
| < 5 | `"none"` |
| 5 – 14 | `"low"` |
| 15 – 29 | `"medium"` |
| ≥ 30 | `"high"` |

**Confidence grade thresholds — `confidence` (HVAC)** (counts from `observation_count_heat` + `observation_count_cool`):

| Observation count | Grade |
|---|---|
| < 5 | `"none"` |
| 5 – 9 | `"low"` |
| 10 – 19 | `"medium"` |
| ≥ 20 | `"high"` |

**EWMA formula for all continuous parameters:**
```
new_value = (1 − alpha) × old_value + alpha × observed_value
```
First observation initialises the cache field directly (no EWMA).

**Ageing (Issue #1512):** `k_active_heat`, `k_active_cool` and `k_passive` are not EWMAs any more. After every commit and on load they are recomputed from the retained `thermal_observations` as a weighted median, weight = grade weight (high 1.0, medium 0.6, low 0.3) × method weight × `0.5 ** (newer / THERMAL_EVIDENCE_HALF_N)` (20), `newer` = the observations after it (order of arrival) that feed the same rate (Issue #1523; was `0.5 ** (age_days / 21)`, which let one fit after a quiet season replace the season-old value in one step). Method weight is 1.0 for observations with a `"method"` key (`run_edge`, `duty_balance`: retired methods whose old observations age out here) and for chart_log passive fits (`source` `endpoint`/`block_ols`), and `THERMAL_LEGACY_OBS_WEIGHT` (0.25) for legacy ones (no `method`: the old post-fit and proxy commits). Inputs: `k_active_heat` ← `hvac_mode "heat"` observations with `k_active`; `k_active_cool` ← `"cool"` with `k_active`; `k_passive` ← `"passive"` observations plus legacy heat/cool `k_passive` values (legacy weight, so they age out); vent modes never feed `k_passive`. On the first load without a `rate_prior`, the current cached values are stored as `rate_prior` with the evidence count `n` behind each (heat count, cool count, passive + heat + cool for `k_passive`) and count as one pseudo-observation weighing `THERMAL_LEGACY_OBS_WEIGHT × n × share` (`k_passive`: the prior's `keep`, halved per 20 new passive observations; heat/cool: halved per 20 retained observations of that rate stamped after it), so nothing jumps on upgrade and the prior gives way as newer observations accumulate (with none, nothing moves); with no observations and no prior the cached value is kept (ageing never makes a rate `None`). Nothing is wiped. The EWMA text below still describes the other fields (solar, vent, swing).

**Parameter routing by `obs["hvac_mode"]` (the tag written at commit time):**

| `hvac_mode` tag | Updates | Guard |
|---|---|---|
| `"heat"` | `k_active_heat` (ageing median, Issue #1512), `observation_count_heat`; legacy observations' `k_passive` ages out at the legacy weight | `_envelope_modes = True`; new run-edge observations carry `k_passive: None` |
| `"cool"` | `k_active_cool` (same), `observation_count_cool` | `_envelope_modes = True`; old run-edge observations carry `k_passive: None` |
| `"passive"` | `k_passive`, `avg_r_squared_passive`, `observation_count_passive` | `_envelope_modes = True` |
| `"vent_window"` | `k_vent_window` (EWMA of `obs["k_passive"]`), `k_solar` (EWMA of `obs["k_solar"]` when `two_param=True`), `observation_count_vent_window` | `_envelope_modes = False` — k_passive EWMA does NOT run |
| `"vent_fan"` | `k_vent_fan` (EWMA of `obs["k_passive"]`), `k_solar` (EWMA of `obs["k_solar"]` when `two_param=True`), `observation_count_vent_fan` | `_envelope_modes = False` |
| `"solar"` | `k_solar` (EWMA of `obs["k_solar"]`), `observation_count_solar` | `_envelope_modes = False` |

**Retired (Issue #587):** `"fan_only"` mode — previously updated `k_vent` (EWMA of `obs["k_passive"]`) and `observation_count_fan_only`. The `elif mode in ("vent_window", "vent_fan"):` branch resolves the target field name (`k_vent_window`/`k_vent_fan`) and count field once via a shared `_ewma_update_field()` helper, rather than two copy-pasted branches — see [§k_vent / fan_only_decay retirement](#k_vent--fan_only_decay-retirement-issue-587).

**Swing update (Issue #1234):** not part of the observation commit. `swing_heat_f` / `swing_cool_f` and their counters are updated by `LearningEngine.record_swing_sample()` from the real on-transition samples (see [Swing Detection](#swing-detection)); a legacy `swing_f` on an old observation is ignored.

---

## Rolling Window Constraints

| Constant | Value | Effect |
|---|---|---|
| `THERMAL_ROLLING_MIN_WINDOW_MINUTES` | 30 min | No commit attempt before this elapsed time; observation keeps accumulating regardless of signal |
| `THERMAL_ROLLING_MAX_WINDOW_MINUTES` | 240 min (4h) | Hard cap: forces commit if `len(samples) >= 5`, else abandons unconditionally; `skip_delta_guard=True` |
| `THERMAL_ROLLING_MIN_DELTA_T_F` | 0.2°F | Minimum indoor temperature range required to commit at min-window point (passive_decay, solar_gain); skipped for vent_window_decay and vent_fan_decay (`skip_delta_guard=True`) |
| `THERMAL_MIN_DECAY_SAMPLES` | 4 | OLS pair floor for rolling-window commits; `_commit_rolling_window_obs` requires `len(samples) >= 5` (= 4 + 1) to guarantee 4 pairs |

**Early commit condition:** `elapsed >= THERMAL_ROLLING_MIN_WINDOW_MINUTES` AND `signal_sufficient=True`. Signal is type-specific:
- `passive_decay`: `max(indoor_temps) − min(indoor_temps) >= THERMAL_ROLLING_MIN_DELTA_T_F`
- `vent_window_decay` / `vent_fan_decay`: indoor range check, additionally suppressed when solar keep-alive guard applies (daytime AND `sf_range < 0.30`); `skip_delta_guard=True` for both (identical to the old `ventilated_decay` behavior, now shared via `_evaluate_vent_split_observation()` rather than duplicated)
- `solar_gain`: indoor range check

**Solar keep-alive guard:** Active during hours 08:00–17:59 when `sf_range < THERMAL_SOLAR_FACTOR_MIN_RANGE (0.30)`. Forces `_vent_signal_sufficient = False` for both `vent_window_decay` and `vent_fan_decay`, deferring early commit until `sf_range` meets threshold or the 240-min hard cap fires.

**Retired (Issue #587):** `fan_only_decay` previously used the same range check with `skip_delta_guard=True`.

---

## Gate Bridge (removed in Issue #1512)

The bridge used to promote `k_vent_window` to a stand-in `k_passive` when `k_passive is None` or `confidence_k_passive == "none"`, in three places: the HVAC commit path (the D17 proxy), `thermal_confidence.physics_eligibility` (`via_bridge`, which bypassed the confidence count and the ODE's per-hour window guard) and `operation_timeline.model_rates`. **All of it is gone.** The open-window rate is a different physical quantity from the closed-house leak rate: using it as `k_passive` overstated the leak, mis-sized every heat rate computed from it and mis-shaped the forecast of homes that had only window data. Owner decision (Issue #1512).

What exists now:
- `physics_eligibility(...)` returns `(eligible, k_passive)` (a deliberate deviation from the original #1512 contract, which kept the 3-tuple shape: the former third `via_bridge` value, always False, was removed in Issue #1512 along with the `k_passive_via_bridge` flag and `CEILING_BRIDGE_TOLERANCE_F`), and `k_vent_window` is accepted but never promoted. Eligibility needs a real `k_passive < 0` and either grade above `"none"`.
- `_build_predicted_indoor_future` has no bridge branch and no `_bridge_guard_applies`; hours with windows open still use `k_vent_window` as the window rate, exactly as before.
- A home with no closed-house rate yet uses the schedule fallback until passive windows learn one. The pooled cycle model does not supply it (its `k_p_cycle` is a diagnostic only).

---

## k_vent / fan_only_decay retirement (Issue #587)

*Retired in Issue #587, alongside the [Defect A](#compute_k_passive_endpoint) and [Defect B](#compute_k_solar) calculation fixes and the `vent_window_decay`/`vent_fan_decay` split described throughout this spec. Tracking: [#587](https://github.com/gunkl/ClimateAdvisor/issues/587), [#851](https://github.com/gunkl/ClimateAdvisor/issues/851), [#852](https://github.com/gunkl/ClimateAdvisor/issues/852).*

### Dead-code confirmation

`k_vent` (from the retired `fan_only_decay` observation type) is confirmed genuinely dead: `_simulate_indoor_physics_v3`'s `ventilation_active` parameter was hardcoded `False` at its sole call site, so `k_vent` never affected a live forecast prediction — regardless of how many `fan_only_decay` observations had committed on a given install. On a real, live install, this manifested as a stale "Air exchange: 0.15/hr" value on the dashboard under a "Calibration: Strong" badge, while the same panel's rejection expander showed 0 kept / 32 skipped fan-only observations for the current 90-day window — the displayed number was carried over from early in the install's life and had nothing left feeding it.

The deeper reason `fan_only_decay` never worked in practice: it requires the fan running with windows **closed**, but a whole-house fan (WHF)'s entire purpose is pulling outside air through **open** windows. Homes that actually run a WHF essentially never produce a `fan_only_decay`-eligible window.

### Removal scope

Removed outright (not deprecated — per this codebase's #133 broken-state-trap discipline of never leaving old/parallel code paths behind): the `fan_only_decay` trigger and abort/commit blocks in `_sample_all_observations`; the `"fan_only"` branch in `_update_thermal_model_cache`; `k_vent`/`ventilation_active` from `_simulate_indoor_physics_v3`'s signature and its `k_eff` computation; `k_vent` from `get_thermal_model()`'s return dict and the coordinator's API-facing dict-builder; `OBS_TYPE_FAN_ONLY_DECAY` from all remaining maps/lists (`_build_learning_health`, `_commit_observation_if_sufficient`'s min-samples map, the sampling interval map, the restart-recovery map, the HVAC contamination tuple); the now-dead `THERMAL_FAN_MIN_SAMPLES`/`THERMAL_FAN_MIN_SIGNAL_F` constants. Old persisted `thermal_observations` entries with `hvac_mode == "fan_only"` are inert historical data — the frontend's `TYPE_LABELS` map keeps a legacy entry so old history still renders correctly, without any code path being able to write that string again.

The ODE's branch-selection condition (which observation-derived parameters are non-`None` enough to attempt physics prediction) uses the conservative form `if _k_solar is not None or _k_vent_window is not None or _k_vent_fan is not None:` rather than assuming `k_solar`/old-`k_vent` were never independently populated on any install.

### EWMA-no-reset decision

`k_vent_window`'s existing accumulated EWMA value is **not** hard-reset on upgrade, even though its *definition* narrowed from "windows open, any fan state" to "windows open, fan/WHF off specifically." Rationale: no reset-on-redefinition precedent exists anywhere in this codebase; unlike a genuinely wrong formula (Defect A), the pre-upgrade `k_vent_window` EWMA isn't "wrong" for its old wider definition — it's a blend of two now-distinct regimes that naturally re-weights toward the true fan-off rate as new, correctly-scoped observations arrive via EWMA's own recency-weighting. A hard reset would zero out months of accumulated signal for houses with sparse fan-off ventilation windows, regressing the gate bridge's physics eligibility for exactly the houses most reliant on it. The backfill-flag rename (see [§Symmetric Application](#symmetric-application)) already accelerates correction for the dominant (chart_log) contributor by forcing one fresh 30-day fan-off-only backfill pass on upgrade.

### Confidence-exclusion decision

`_grade_passive_confidence()` drops `observation_count_fan_only` from the envelope (`k_passive`) confidence count outright — it does **not** replace it with `observation_count_vent_window`/`observation_count_vent_fan`. The original `fan_only_decay` inclusion was justified because fan-only-no-windows genuinely resembles passive decay with a small forced-convection perturbation — a defensible approximation. Window-open decay (and especially fan-driven ventilation) are **not** close proxies for envelope-only decay: they measure a materially larger, different rate (the same premise behind the gate-bridge guard's own over-prediction concern, and behind the D17 bridge-proxy's forced `"low"` confidence grade). Folding either vent count into *envelope* confidence would be scientifically wrong in a way the original fan_only inclusion was not.

This is a real, intentional behavior change: houses that previously got confidence credit from `fan_only_decay` observations will show a slightly lower `confidence_k_passive` after upgrade. This is expected, not a regression — flagged explicitly in the CHANGELOG.

### Forecast-ODE scope boundary — k_vent_fan is learned/displayed but not wired into per-hour forecast selection

`k_vent_fan` is learned (via `vent_fan_decay` observations) and displayed (dashboard, `get_thermal_model()`, engine diagnostics) exactly like `k_vent_window`. However, `_build_predicted_indoor_future()`'s per-hour selection logic is **unchanged** from before Issue #587: window-open forecast hours still substitute `k_vent_window` only (`_k_passive_for_hour = _k_vent_window if (_hour_windows_open and not _k_passive_via_bridge) else _k_passive`, `coordinator.py` ~L10647-10650). `k_vent_fan` has no equivalent per-hour substitution slot.

**This is a deliberate scope boundary, not an oversight.** There is genuinely no forecast-time fan/WHF schedule to key a per-hour fan-active computation off — `classification`'s window fields are `window_open_time`/`window_close_time`/`windows_recommended` only; no fan/WHF-schedule field exists anywhere in the classification or config model. Retrofitting a forecast fan-schedule concept (predicting *when* the WHF will run, not just *that* it has run historically) is its own future "dedicated design pass," out of scope for #587. A regression test confirms `k_vent_fan`'s mere presence in the thermal model dict doesn't change any current forecast output — its only live consumers today are display surfaces, not the ODE.

---

## Swing Detection

*Redefined by Issue #1234 (v0.8.34); full description in [05-LEARNING-ENGINE-DESIGN.md](05-LEARNING-ENGINE-DESIGN.md) "Thermostat Swing Detection".*

**Definition:** the thermostat's own hysteresis, sampled at each real on-transition:
`swing_heat_f = setpoint - indoor` at `hvac_action` -> heating; `swing_cool_f = indoor - setpoint` at `hvac_action` -> cooling. One-sided; heat and cool independent. Replaces `abs(T_end - T_start) / 2` (half the rise per run).

**Not on the k-fit path:** sampled by `coordinator.swing.async_track_edges()` at the edge, judged when the cycle ends via the shared pure `swing.evaluate_swing_cycle`. A rejected k_active fit no longer drops the sample, and `THERMAL_HVAC_MIN_SIGNAL_F` no longer gates it.

**Exclusions:** on-transition within `THERMAL_SWING_SETPOINT_CHANGE_WINDOW_S` (120 s) of a setpoint/HVAC-mode change; phantom (mode-fallback, `hvac_action` idle/off) sessions; `hvac_action` flapping (on-transition within `THERMAL_SWING_REARM_WINDOW_S` (60 s) of the previous off-transition in the same direction); wrong-direction runs; non-positive values; values outside `[THERMAL_SWING_MIN_F (0.1), THERMAL_SWING_MAX_F (5.0)]`.

**Thermostats with no `hvac_action`:** sampling uses only real `hvac_action` heating/cooling edges, so a thermostat that never reports `hvac_action` never learns a swing and stays at `THERMAL_SWING_DEFAULT_F` (1.5 F, "estimated").

**Estimator:** median of the last `THERMAL_SWING_ESTIMATOR_WINDOW` (15) samples, on the primary indoor reading (never the sleep-window swap). Resolution is inferred from the readings themselves in the configured unit (`swing.infer_resolution_f`: whole F -> 1.0, half F -> 0.5, whole C -> 1.8 F, half C -> 0.9 F, finer such as an Ecobee's tenths -> 0.0); with fewer than 3 distinct readings it falls back to the source (sensor/input_number 0.0; `climate_fallback` one whole degree of the configured unit: 1.0 F, or 1.8 F on Celsius). A quantised sample is `setpoint - k`, true value within +/- resolution/2.

**Coast overshoot:** not collected yet (#1233).

**Storage (`thermal_model_cache`):** `swing_heat_f`/`swing_cool_f`, `swing_*_samples`, `swing_*_resolution_f`, `swing_*_off_point_f` (stop point, kept separate), `observation_count_swing_*`, `swing_definition_version` (migration marker: caches without the current value are nulled on load). Issue #1233 adds, all additive and downgrade-safe: `swing_*_audit` (the newest 50 judged cycles per mode with their inputs and reject reason), `swing_*_reject_counts` (cumulative per reason), and the separate coast fields `coast_*_samples`, `coast_*_f`, `coast_*_past_setpoint_f`, `observation_count_coast_*` (peak after heat-off / trough after cool-off; never part of the swing - see [05](05-LEARNING-ENGINE-DESIGN.md) "Coast overshoot"). `get_thermal_model()` adds `swing_definition`, `swing_debug` and the `coast_*` values.

**Comfort tolerance (Issue #1258):** the learned swing (default 1.5 F, floor 0.5 F, capped at 2.5 F for this purpose only) is the tolerance below the floor / above the ceiling inside which no comfort incident, violation minute or stall alert is raised, while the thermostat mode matches the direction; see [08-COMPUTATION-REFERENCE.md](08-COMPUTATION-REFERENCE.md) 5e-vii.

**Default for display:** `THERMAL_SWING_DEFAULT_F = 1.5 F` - used when the observed value is None (`swing_heat_f_display` / `swing_cool_f_display` in `get_thermal_model()` output).

**Confidence tiers:**

| `observation_count_swing_heat` or `_cool` | Grade |
|---|---|
| 0 (`< THERMAL_SWING_CONF_LOW = 1`) | `"none"` |
| 1-2 (`< THERMAL_SWING_CONF_MEDIUM = 3`) | `"low"` |
| 3-9 (`< THERMAL_SWING_CONF_HIGH = 10`) | `"medium"` |
| 10+ | `"high"` |

---

## Dual Estimator Framework

*Added in v0.3.45 (Issue #146). Applies to `_run_passive_chart_log_fit`, `_run_vent_window_chart_log_fit`, and `_run_vent_fan_chart_log_fit` (the latter two are thin wrappers around a shared `_run_vent_chart_log_fit_impl`, since Issue #587's split of `_run_ventilated_chart_log_fit`).*

### Motivation

Thermostat quantization defeats the consecutive-pair OLS estimator. The raw samples produce near-zero R² while the early endpoint estimator converged too slowly, yielding estimates 3–5× too large.

| Metric | Value | Impact |
|---|---|---|
| Overnight passive drift | ≈0.25°F/hr | Produces 0.021°F per 5-min interval |
| Thermostat quantization | 1°F | Dwarfs the signal; nearly all rate pairs are zero |
| Consecutive-pair R² | ≈0.02 | Almost all windows rejected |
| Early convergence (8 windows @ α=0.05) | 66.3% weight still on prior (`(1-0.05)^8`) | Slow adaptation to true value |
| Resulting k estimates | 3–5× too large | Overnight predicted indoor dips 8–10°F below actual |

The dual-estimator framework runs both methods on every overnight window and selects per-night based on data quality. Backfill v2 reprocesses 30 days to converge via EWMA, reaching ≈99% weight in 30 medium-grade updates.

### Estimator A — Endpoint

*Updated Issue #587 (Defect A fix) — see [§OLS Functions — compute_k_passive_endpoint](#compute_k_passive_endpoint) for the full spec.*

`compute_k_passive_endpoint()`: bisection root-find of the k whose RK4 forward-integration of `dT/dt = k*(T − T_out(t))` — against the window's real per-sample outdoor trace, piecewise-linearly interpolated — reproduces the observed `T_end` from `T_start`.

- **No longer** the old closed-form `k = ln((T_end − T_out_avg) / (T_start − T_out_avg)) / Δt_hours`, which assumed outdoor temperature was constant across the window and was measurably biased (1.3x–1.9x) on real overnight windows — see the linked spec section for the full before/after.
- Uses only the bookend indoor readings of the window (`T_start`/`T_end`); immune to mid-window indoor sensor blips that corrupt interior samples — this part of #141's original design is unchanged
- Natural regime filter: no root in `[k_min, k_max]` ⇒ `None`, playing the same role the old `ratio<=0`/`ratio>=1.0` reject played
- No R² (returns `r_squared=None`); grade always `"low"`
- Source label: `"endpoint"`

### Estimator B — Block-Averaged OLS

`compute_k_passive_blocks()` on the window's chart_log entries (see [§OLS Functions — compute\_k\_passive\_blocks](#compute_k_passive_blocks)).

- 60-min blocks, minimum 6 blocks (≥6h window)
- Produces a meaningful R² (typically 0.5–0.8 on clean overnight windows)
- Source label: `"block_ols"`

### Solar Guard

Both extractors (`_extract_passive_windows`, `_extract_ventilated_windows`) accept only windows where both the start **and** end timestamps fall within local hours 20:00–08:00 (i.e., neither end is in the 08:00–19:59 daytime band). `_is_solar_hour(ts_str)` returns `True` when local hour is 8–19. Any window touching a solar hour is dropped.

This prevents solar-heated afternoon samples from contaminating the passive decay estimate for both estimators simultaneously.

### Per-Night Selection (`_select_estimator`)

`_select_estimator(result_a, result_b) -> dict | None`

Both A and B always run. The decision table selects one result and sets the final `grade`:

| A-valid | B-valid | R²_B | Agree (≤30% rel diff)? | Selection | Grade |
|---|---|---|---|---|---|
| no | no | — | — | `None` | — |
| yes | no | — | — | A | `low` |
| no | yes | < 0.20 | — | `None` | — |
| no | yes | 0.20–0.49 | — | B | `low` |
| no | yes | ≥ 0.50 | — | B | `medium` |
| yes | yes | < 0.20 | — | A | `low` |
| yes | yes | 0.20–0.49 | yes | B | `low` |
| yes | yes | 0.20–0.49 | no | A | `low` |
| yes | yes | ≥ 0.50 | yes | B | `medium` |
| yes | yes | ≥ 0.50 | no | A | `low` |

Agreement is defined as `abs(k_A − k_B) / max(abs(k_A), abs(k_B)) <= THERMAL_DUAL_AGREE_REL (0.30)`.

Thresholds: `THERMAL_DUAL_OLS_GOOD = 0.50` (medium grade boundary), `THERMAL_DUAL_OLS_OK = 0.20` (B-valid floor).

When both estimators are valid, `_select_estimator` logs an INFO line:
```
chart_log dual_estimator passive: k_A=−0.021 k_B=−0.019 R²_B=0.63 agree=True source=block_ols grade=medium
```

`observation_count_passive` increments by 1 per committed window regardless of which estimator won.

### Backfill v2

New flags `_passive_k_backfill_v2` and `_vent_k_backfill_v2` (distinct from the v1 `_passive_k_backfill` flag). Persisted in `_build_state_dict`, restored in `async_restore_state`.

On startup, if `_passive_k_backfill_v2` is `False`, `_run_passive_chart_log_fit(backfill=True)` processes the last 30 days of chart_log entries through the full dual-estimator pipeline. Each selected window commits one EWMA update. At medium grade (α=0.15), 30 updates converge to ≈99% of the true value: `1 − (0.85)^30 ≈ 0.990`. Same for `_vent_k_backfill_v2` via `_run_ventilated_chart_log_fit(backfill=True)`.

### Symmetric Application

`_run_vent_window_chart_log_fit`/`_run_vent_fan_chart_log_fit` (both thin wrappers around `_run_vent_chart_log_fit_impl(fan_state=..., hvac_mode_tag=..., backfill=...)`, Issue #587) follow the same structure: extract windows filtered by `fan_state` with solar guard → per-window run A + B + `_select_estimator` → `record_thermal_observation`. The vent-split paths write to `k_vent_window`/`k_vent_fan` respectively rather than `k_passive`, but the estimator machinery (`compute_k_passive_blocks`, `_vent_endpoint_estimate` — renamed from `_ventilated_endpoint_estimate`, same shared body as `_passive_endpoint_estimate` uses, now fixed by `compute_k_passive_endpoint()` — `_select_estimator`) is reused unchanged and identically by both fan-state variants.

Backfill flags renamed on upgrade (deliberate, not just additive — see [§k_vent / fan_only_decay retirement](#k_vent--fan_only_decay-retirement-issue-587)): `_vent_k_backfilled`/`_vent_k_backfill_v2` → `_vent_window_k_backfilled`/`_vent_window_k_backfill_v2`, plus new `_vent_fan_k_backfilled`/`_vent_fan_k_backfill_v2`. The rename forces a fresh one-time 30-day backfill under the new fan-off-only filter on upgrade — idempotent, and desirable since the old flag's backfill ran under the wider (fan-state-agnostic) definition.

---

## Solar Factor

**Scope:** `_solar_factor(local_hour, phase_offset_h)` in `coordinator.py`. Determines how much solar gain to add to the ODE at a given local hour. Used by `_simulate_indoor_physics_v3`, `_build_predicted_indoor_future`, ventilated-decay sample injection, and the `solar_gain` observation trigger.

### Signature

```python
def _solar_factor(
    local_hour,                                              # int | float; local clock hour
    phase_offset_h=THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT,   # default = 2 (peak at 3pm)
) -> float
```

**Pre-conditions:**
- `local_hour` must be an `int` or `float`; any other type returns `0.0`
- `phase_offset_h` is read from `get_thermal_model()["solar_phase_offset_h"]` at each call site, falling back to `THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT = 2` when the learned value is not yet available

### Algorithm

```python
effective_hour = int(local_hour) - int(round(phase_offset_h))
if effective_hour < THERMAL_SOLAR_DAYTIME_START_H:  # 8
    return 0.0
if effective_hour >= THERMAL_SOLAR_DAYTIME_END_H:  # 18
    return 0.0
# sin curve over [8, 18), peak at effective_hour = 13
angle = (
    (effective_hour - THERMAL_SOLAR_DAYTIME_START_H) / (THERMAL_SOLAR_DAYTIME_END_H - THERMAL_SOLAR_DAYTIME_START_H) * π
)
return max(0.0, sin(angle))
```

`effective_hour = 13` → `sin(π/2) = 1.0` (global maximum).

### Peak Mapping by Offset

| `phase_offset_h` | `effective_hour` at `local_hour = 13 + offset` | Solar factor | Real-world peak |
|---|---|---|---|
| 0 | 13 | 1.0 | 1:00 PM (old hard-coded behavior) |
| 1 | 13 | 1.0 | 2:00 PM |
| 2 | 13 | 1.0 | 3:00 PM (default prior — `THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT`) |
| 3 | 13 | 1.0 | 4:00 PM |
| 4 | 13 | 1.0 | 5:00 PM |

### Algebraic Correctness

The formula satisfies `_solar_factor(13 + n, n) == 1.0` for all integer `n` in [0, 4]:

```
effective_hour = int(13 + n) - int(round(n)) = 13
sin(angle at effective_hour=13) = sin(π/2) = 1.0
```

This is the scientific proof for test `test_peak_at_15_with_offset_two` (and all offset variants).

### Call-site update pattern

All existing `_solar_factor(hour)` calls must be updated to pass `phase_offset_h`. The coordinator reads the offset once per prediction cycle:

```python
_phase_offset = self._solar_phase_offset  # float; updated each _async_update_data
# … per-hour loop:
sf = _solar_factor(h, _phase_offset)
```

`self._solar_phase_offset` is an instance attribute initialised to `THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT` and refreshed from `get_thermal_model()["solar_phase_offset_h"]` on each coordinator update cycle.

### Invariants

- Return value is always in [0.0, 1.0]
- Returns `0.0` when `local_hour` is not a numeric type (guards against `MagicMock` test stubs)
- Returns `0.0` for `effective_hour < 8` or `effective_hour >= 18` regardless of offset

---

## Solar Phase Offset Learning

**Scope:** `_estimate_solar_phase_offset`, `_run_solar_phase_chart_log_fit`, and `update_solar_phase_offset` in `coordinator.py` / `learning.py`. Learns the home's thermal lag from chart_log daytime passive windows. Writes `solar_phase_offset_h` to `thermal_model_cache` via EWMA.

### Core Concept

Buildings with high thermal mass absorb solar radiation through the afternoon and re-radiate it as heat into the interior, causing the indoor temperature peak to lag the solar peak by 2–4 hours. This lag is home-specific and must be learned, not hard-coded. The phase offset calibrates `_solar_factor` to match the home's actual thermal inertia.

### Phase Observation Formula

```
phase_obs = actual_indoor_peak_hour - 13
```

`actual_indoor_peak_hour` is the local hour of the maximum indoor temperature in the chart_log window. The value 13 is the no-offset solar peak hour. A `phase_obs` of 2 means the indoor peak occurred at 3pm — exactly 2 hours after the no-offset solar peak.

### EWMA Update Formula

```python
new_value = (1 - THERMAL_SOLAR_PHASE_ALPHA) × solar_phase_offset_h
           + THERMAL_SOLAR_PHASE_ALPHA × clamp(phase_obs, THERMAL_SOLAR_PHASE_OFFSET_MIN, THERMAL_SOLAR_PHASE_OFFSET_MAX)
```

| Constant | Value | Meaning |
|---|---|---|
| `THERMAL_SOLAR_PHASE_ALPHA` | 0.10 | Slow EWMA — building physics changes only with major renovation |
| `THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT` | 2 | Prior before any learning (peak at 3pm) |
| `THERMAL_SOLAR_PHASE_OFFSET_MIN` | 0 | Lower clamp bound (no advance of solar peak) |
| `THERMAL_SOLAR_PHASE_OFFSET_MAX` | 4 | Upper clamp bound (peak at 5pm maximum) |

**First observation:** Initialises `solar_phase_offset_h` directly to the clamped `phase_obs` — no EWMA blend on the first update (same pattern as all other thermal parameters).

### Valid Window Criteria

A chart_log window is eligible for a phase observation only when all six conditions are met:

1. **HVAC off throughout:** `hvac` field is not `"heating"` or `"cooling"` for every entry
2. **Fan off throughout:** `fan` field is falsy for every entry
3. **Windows closed throughout:** `windows_open` field is `False` for every entry
4. **Daytime span:** all entries fall within local hours 08:00–20:00
5. **Minimum window span:** `last_entry_ts − first_entry_ts >= THERMAL_SOLAR_PHASE_MIN_WINDOW_H (4h)`
6. **Minimum entry count:** `len(window_entries) >= THERMAL_SOLAR_PHASE_MIN_ENTRIES (3)`
7. **Sufficient solar signal:** `max(indoor) − min(indoor) >= THERMAL_SOLAR_PHASE_MIN_DT_F (1.5°F)` — distinguishes a real solar rise from sensor noise
8. **Not a leading peak:** the maximum indoor temperature must NOT be the first entry — a first-entry peak means the window captured the tail of a prior peak, not a rise. A last-entry peak is acceptable (the window end may have truncated a still-rising temperature)

### Rejection Codes

| Code | Condition | Constant |
|---|---|---|
| `REJECT_TOO_FEW_SAMPLES` | `len(window_entries) < THERMAL_SOLAR_PHASE_MIN_ENTRIES` | Existing constant |
| `REJECT_WINDOW_TOO_SHORT` | Window span < `THERMAL_SOLAR_PHASE_MIN_WINDOW_H` | New in v0.3.46 |
| `REJECT_SMALL_DELTA` | Indoor ΔT < `THERMAL_SOLAR_PHASE_MIN_DT_F` | Existing constant |
| `REJECT_NO_INTERIOR_PEAK` | Peak is at the first entry (`peak_idx == 0`) — a last-entry peak is accepted | New in v0.3.46 |

### New Functions

**`_estimate_solar_phase_offset(window_entries) → (float | None, str | None)`**

- **Input:** list of chart_log entry dicts (fields: `ts`, `indoor`, `outdoor`, `hvac`, `fan`, `windows_open`)
- **Pre-conditions:** all valid window criteria above
- **Computation:** find `idx = argmax(indoor values)`; reject if `idx == 0` (leading peak, not a rise); compute `phase_obs = local_hour(ts[idx]) − 13`
- **Post-conditions:** returns `(phase_obs_clamped, None)` on success; `(None, reject_code)` on any failure
- **Invariant:** exactly one of `phase_obs` or `reject_code` is non-None

**`_run_solar_phase_chart_log_fit(backfill=False)`**

- **Purpose:** iterates daytime passive windows in the chart_log and calls `_estimate_solar_phase_offset` on each, calling `self.learning.update_solar_phase_offset(phase_obs, THERMAL_SOLAR_PHASE_ALPHA)` on each accepted window. When `backfill=True`, scans the last 30 days; when `backfill=False`, scans only the last 2 days (most-recent qualifying window only via `windows[-1:]`)
- **Backfill flag:** `_solar_phase_backfill: bool` persisted in state. On startup, if `False`, runs in `backfill=True` mode over the last 30 days and sets flag to `True`
- **Call site:** called once at startup (inside the chart_log processing block in `_async_update_data`) when `_solar_phase_backfill` is `False`. No incremental per-cycle call is made after the backfill flag is set

**`learning.update_solar_phase_offset(observed_h, alpha)`**

- Applies EWMA update to `thermal_model_cache["solar_phase_offset_h"]`
- On first call (value is `None`), initialises directly: `solar_phase_offset_h = clamp(observed_h, MIN, MAX)`
- Thread-safe: called only from the coordinator's async context

### `_build_learning_health` update

`REJECT_WINDOW_TOO_SHORT` and `REJECT_NO_INTERIOR_PEAK` must be added to `all_reason_codes` in `_build_learning_health()` in `coordinator.py` so they appear in the rejection summary exposed to the AI investigator and dashboard.

---

## Engine Visibility

**Scope:** `get_engine_status()` in `learning.py`; REST endpoint in `api.py`; dashboard card in `index.html`; AI context in `ai_skills_context.py`; CLI tool `tools/engine_status.py`.

### `get_engine_status()` Return Shape

`learning.get_engine_status() → dict`

```python
{
    "k_passive": {
        "active": bool,  # True when k_passive is not None
        "value": float | None,  # current thermal_model_cache["k_passive"]
        "confidence": str,  # "none" | "low" | "medium" | "high"
    },
    "k_solar": {
        "active": bool,
        "value": float | None,
        "confidence": str,  # derived from observation_count_solar (same grade thresholds as k_passive)
    },
    "solar_phase_offset_h": {
        "active": bool,  # True when solar_phase_offset_h is not None
        "value": float | None,
    },
    "k_vent_window": {
        "active": bool,
        "value": float | None,
    },
    "k_vent_fan": {
        "active": bool,
        "value": float | None,  # display-only — not wired into forecast/nat-vent timing;
        # see the forecast-ODE scope boundary note under k_vent/fan_only_decay retirement.
    },
    "k_active_hvac": {
        "active": bool,  # True when k_active_heat or k_active_cool is not None
        "value": {"heat": float | None, "cool": float | None},  # k_active_heat and k_active_cool
    },
    "ode_version": str,  # "v3" when k_solar or k_vent_window/k_vent_fan present; "basic" otherwise. The
    # old bare "k_vent" (fan_only_decay) key is retired (Issue #587) and never appears.
    "physics_eligible": bool,  # True when the ODE prediction path is currently active
    "physics_eligible_reason": str,  # human-readable explanation of eligibility state
}
```

**`physics_eligible_reason` values** (returned by `get_engine_status()` and printed by `tools/engine_status.py`). Since Issue #1277 both use `thermal_confidence.explain_physics_eligibility()`, the same rule `_build_predicted_indoor_future` applies (`thermal_confidence.physics_eligibility()`), (no gate bridge since Issue #1512). Checked in this order:

| Condition | `physics_eligible` | Reason string |
|---|---|---|
| `k_passive < 0` and either grade above `"none"` | true | `f"k_passive + confidence (passive={p}, hvac={h})"` |
| `k_passive is None` | false | `"k_passive not yet learned (needs a closed-house rate; no k_vent_window substitute)"` |
| `k_passive >= 0` (wrong sign) | false | `"k_passive has wrong sign"` |
| both grades `"none"` | false | `"confidence insufficient (none)"` |

All grades are computed live from the observation counts (`thermal_confidence.grade_passive_confidence` / `grade_hvac_confidence` / `grade_solar_confidence`). They are **not** stored: `thermal_model_cache` no longer carries `confidence_k_passive` / `confidence_k_hvac` (seeded `"none"` and never refreshed before Issue #1277; dropped on load). The plain `confidence` key is still written back by `get_thermal_model()`. `grade_passive_confidence` counts `observation_count_passive` plus the `rate_prior["k_passive"]["n"] × keep` evidence (`keep` halves per 20 new passive observations, never with time alone) (passive + heat + cool counts only for a cache with no prior yet), because heat/cool runs no longer write `k_passive` (Issue #1512).

### Exposure Points

| Consumer | Mechanism |
|---|---|
| REST API | `GET /api/climate_advisor/engines` returns `get_engine_status()` JSON directly |
| Dashboard Debug tab | "Prediction Engines" card in `index.html`; table: engine \| active \| value \| confidence; auto-refreshes with status panel |
| AI investigator | `ACTIVE_PREDICTION_ENGINES` section prepended to activity context in `ai_skills_context.py`; plain-text table for LLM consumption |
| CLI tool | `tools/engine_status.py` reads learning DB via SSH (same pattern as `tools/learning_db.py`), prints formatted table; `--history` flag also tails `ha_logs.py --thermal` and greps for engine activation events |

### `get_thermal_model()` additions

`solar_phase_offset_h` is included in the `get_thermal_model()` return dict. Downstream consumers (`coordinator.py`, `api.py`, `ai_skills_context.py`) read from this output, not from `thermal_model_cache` directly.

---

## Observation Pipeline Failure Modes

*Issue #1512 note: the #156 entries below are history of the pre-#1512 pipeline (`samples` key, `post_heat_samples`, startup recovery of a post-heat phase). The pipeline no longer has a post-heat phase; the Known Rejection Patterns table is current.*

This section documents failure modes in the HVAC observation pipeline that have been diagnosed and fixed, and known operational rejection patterns. Understanding these modes is essential when interpreting `--rejections` output or investigating `k_active_cool=None` on a home with active AC cycling.

### Fixed: `"samples": []` Key Shadow (Issue #156)

**Root cause:** `_start_hvac_observation` previously created the observation dict with both a `"samples": []` key and an `"active_samples": []` key. Any code that called `obs.get("samples", ...)` received the empty `[]` immediately — the `"active_samples"` key (where real data was appended) was never reached.

**Symptoms:** `k_active_cool=None` and `k_active_heat=None` despite HVAC cycling normally. Rejection log would show `n=0` for hvac_heat/hvac_cool entries with non-zero elapsed time. The 5-min polling tick was appending samples to `active_samples`, but commit-path code reading `"samples"` always saw an empty list.

**Resolution (v0.3.50):** The `"samples": []` key was removed from the HVAC obs dict at creation time. Only `"active_samples"` and `"post_heat_samples"` are used for HVAC types. The commit-path and startup-recovery code was updated to read these keys explicitly.

**Detection:** If `--rejections --type hvac_cool` shows repeated entries with `n=0` and elapsed > 0, and the coordinator version predates v0.3.50, this is the likely cause.

### Fixed: Startup Recovery Discarding All HVAC Pending Observations (Issue #156)

**Root cause:** The startup recovery loop (run on HA restart to decide whether in-flight observations are worth continuing or should be abandoned) used `obs.get("samples", [])` for all observation types. For HVAC types with the `"samples"` shadow bug, this always returned `[]`, and recovery immediately abandoned every pending HVAC observation with `n=0`.

**Resolution (v0.3.50):** Startup recovery is now phase-aware for HVAC types:
- `_phase == "post_heat"`: reads `post_heat_samples`, requires `min_s = THERMAL_MIN_POST_HEAT_SAMPLES (4)`
- `_phase == "active"` (default): reads `active_samples`, requires `min_s = 1` — any sample is worth recovering so the post-heat window can continue after restart
- Backward-compat fallback: if `active_samples` is empty (pre-fix persisted obs), falls back to `obs.get("samples", [])`

Non-HVAC types (passive_decay, vent_window_decay, vent_fan_decay, solar_gain) use the generic `obs.get("samples", obs.get("active_samples", []))` path.

### Fixed: `_abandon_observation` Reporting n=0 (Issue #156)

**Root cause:** The rejection log entry's `n` field was always computed from `obs.get("samples", [])` — the shadowed empty list — rather than the actual sample count.

**Resolution (v0.3.50):** `_abandon_observation` now reads sample count from the correct key per type: `active_samples` for HVAC active-phase observations, `post_heat_samples` for post-heat, and `samples` for rolling-window types. Rejection log entries now show real sample counts.

**Debugging note:** Rejection log entries with `n=0` and elapsed > a few minutes in pre-v0.3.50 coordinators are a strong signal that the shadow bug was active — those observations had real data that wasn't being counted.

### Enhancement: Event-Driven Sampling (Issue #156)

**Context:** The 5-min polling tick (`_sample_all_observations`) can miss short HVAC cycles entirely. A cycle that starts and ends between two polling ticks produces only 1 initial sample — yielding 0 consecutive pairs for OLS. `k_active` is never fitted.

**Resolution (v0.3.50):** `_async_thermostat_changed` now appends a sample to `active_samples` when HVAC action is active at the time of any thermostat state change (temperature update, attribute change). A 60-second decimation gate prevents duplicate samples within the same minute.

**Effect:** Short cycles (1–4 min) now accumulate 3–10 event-driven samples if the thermostat is chatty, making single-point fallback (`compute_k_active_single_point`) much more likely to succeed for these sessions.

### Known Rejection Patterns

These rejection patterns in `--rejections` output are expected and do not indicate bugs:

| Rejection reason / pattern | Meaning | Action |
|---|---|---|
| `new_session_started` (repeated for hvac_cool/hvac_heat) | HVAC started a new session before the previous pending observation finished. Operational (normal on short-cycling systems). | Expected: the cycle model records every cycle regardless. |
| `cycle_too_short` | The cycle ran under 3 minutes. | Normal for very short cycles. |
| `cycle_signal_below_resolution` | The room moved fewer than three sensor steps. On a 1 °F sensor a short cycle is not a measurement; the model stays on its prior and says so (grade `low`). | Expected on whole-degree thermostats; honest, not a fault. |
| `cycle_excluded_window_fan`, `cycle_setpoint_change` | A window or fan, or a setpoint change, confounded the cycle. | Expected; the cycle is skipped, not guessed at. |
| `cycle_gap_restart`, `cycle_thermostat_unavailable` | A restart or an unavailable thermostat cut the cycle; only its clean pre-gap part is used. | Operational. |
| `hvac_run_too_short`, `hvac_signal_below_resolution`, `no_k_passive` | **Historical**: written by the retired per-run estimator, still in stored history until they age out. | Ignore on new data; they will not recur. |
| `fan_activated`, `hvac_mode_switch` | A fan start or a heat/cool switch ended the run's observation. Operational. | Expected. |
| `n=0, delta_t=0.00°F` on HVAC types | Pre-#1512 pipeline artefact (consecutive-pair OLS on a coarse sensor). | Historical only. |
| `max_window_exceeded` on rolling types | Passive/vent observation ran for 4 hours without meeting signal threshold. | Not a bug — the 240-min hard cap forces a commit or abandon when signal is never sufficient. |
| `REJECT_OLS_BAD_FIT` (R² < 0.20) on passive_decay | Consecutive 5-min pair OLS on 1°F thermostat data structurally fails; see §Dual Estimator Framework. | The chart_log dual-estimator (Estimator B) handles this. Active passive_decay observations supplement with real-time data. |

---

## Invariants

The following conditions must always hold after a successful commit and EWMA update:

1. **k_passive sign:** Every value in `cache["k_passive"]` is negative (`k_p < 0`). The `REJECT_OLS_WRONG_SIGN` check in `compute_k_passive` and the `THERMAL_K_PASSIVE_*` bounds enforce this before any value reaches the cache. There is no bridge proxy path any more (Issue #1512).

2. **k_vent_window / k_vent_fan sign:** Both are always ≤ 0 in cache when valid — same 1-param/2-param OLS bounds apply to `vent_fan_decay` as to `vent_window_decay` (Issue #587). A value of exactly 0.0 is physically valid (perfectly inert home with zero ventilation effect) and produces a flat ODE prediction.

3. **k_solar sign:** `k_solar` is always non-negative. The bounds check `0.0 <= k_solar <= THERMAL_K_SOLAR_MAX_F_PER_HR` in `_commit_event_from_dict` and the mean-rate sign check (`if mean_rate < 0: reject`) for solar_gain observations enforce this.

4. **Separation of envelope and ventilation:** The guard `_envelope_modes = mode not in ("vent_window", "vent_fan")` in `_update_thermal_model_cache` ensures that `vent_window` and `vent_fan` observations never write to `cache["k_passive"]`. Only `"heat"`, `"cool"`, and `"passive"` modes update the envelope decay estimate. (Retired Issue #587: the old guard was `mode not in ("fan_only", "ventilated")`.)

5. **Rejection code exclusivity:** `compute_k_passive` returns exactly one of `(k_passive, rejection_code)` as non-None. The function never returns both `k_passive` and a `rejection_code` as non-None simultaneously.

6. **Obs cap (Issue #1523):** each kind (`hvac_mode`) of `thermal_observations` keeps at most its share of `THERMAL_OBS_CAP` (200; `THERMAL_OBS_KIND_CAPS`), or the count it held when the shares arrived if that was larger (one in, one out). A new observation evicts only its own kind's oldest; nothing is trimmed by date and load trims nothing. (Was: a 90-day trim from today and the newest 200 overall on every commit, which evicted a kind that went quiet for a season.)

7. **Rejection log cap:** Each obs_type bucket in `rejection_log` is capped at 100 entries. Both `_abandon_observation()` in coordinator and `load_state()` enforce this cap.

8. **HVAC cycles never feed the closed-house rate (Issues #1512/#1516):** the cycle model writes only `cycle_fit_*` and (v3-primary) `k_active_*`; its own leak `k_p_cycle` is a diagnostic, and old run-edge observations carry `"k_passive": None`, so a heating or cooling cycle can never move `k_passive`; and `k_vent_window` is never promoted to `k_passive` anywhere (learning, eligibility, timeline, forecast).

9. **ODE k_passive must be negative for exponential decay:** `_simulate_indoor_physics` and `_simulate_indoor_physics_v3` use `exp(k_passive * dt_hours)`. With `k_passive < 0` this decays toward `t_outdoor`; with `k_passive = 0` the division-by-zero branch uses linear extrapolation (`t_start + q * dt_hours`). A `k_passive` of exactly 0.0 would route to the linear branch, but eligibility requires `k_passive < 0`, so that branch is not reached from the learned rate.
