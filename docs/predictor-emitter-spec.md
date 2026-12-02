<!-- Nav: ← [Predictor v4 Spec](predictor-v4-spec.md) | → [predictor_emitter.py](../custom_components/climate_advisor/predictor_emitter.py) | ↔ [Prediction Engines Spec](prediction-engines-spec.md) [Debugging Guide](09-DEBUGGING-GUIDE.md#prediction-backtest-toolspredict_backtestpy-issue-1230-r1) -->

# Predictor Emitter - Territory Spec (Tier 3, Issue #1775)

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| What is the emitter model and who is it for? | A separate indoor-temperature prediction model for homes heated through an emitter: hot-water radiators, underfloor heating, storage or oil-filled heaters. Heat from these arrives in the room slowly and keeps arriving after the thermostat stops. v4 treats heat as acting on the room air at once, so on such a home it reads the lag as a better-insulated house (a low `a_o`, 34-50 % too low in the idealised tests) and predicts warm-up 0.4-0.7 F too fast in the first hour. Forced-air homes are never affected. | [Model](#model) |
| Does anything use it today? | No. Phase 0 (this change, 0.9.106) is a pure module plus offline backtest support. It is not registered as a prediction engine, no coordinator, control, storage, option or UI code reads it, and v4, v3 and the cycle model are unchanged. Nothing is user-visible. | [Phases](#phases) |
| What does it add to v4? | One parameter, `tau_e` (the emitter time constant, hours; bounds 0.05-3 h, 0.05-8 h for underfloor / storage). With `tau_e` -> 0 the model IS v4's (nested; tested step for step against `predictor_v4.rollout`). | [Model](#model) |
| How is it checked before anything can choose it? | `python tools/predict_backtest.py --engine emitter` scores it walk-forward next to v4 and "no change" on the same anchors, and prints each week's `tau_e` and evidence. | [Offline scoring](#offline-scoring) |
| When may it be promoted? | Emitter MAE at 1, 4 and 12 h at least 0.05 F below v4's over 14 or more heating days; the 2 h bias after a heating start and after a stop at least halved; forced-air zones show no `tau_e` evidence. | [Promotion criteria](#promotion-criteria) |
| How does a home get identified as an emitter home? | Suggest-only evidence from the fit (`emitter_evidence`): `tau_e` above 0.3 h AND the fit cost cut by at least 5 % against the model's own `tau_e = 0` fit. Phase 0 computes it and wires it nowhere. | [Evidence](#evidence) |

## Scope

- **File:** `custom_components/climate_advisor/predictor_emitter.py` (pure Python; no `hass` import; strict-typed, listed in `.strict-typing`).
- **Own versioning:** `EMITTER_SCHEMA_VERSION = 1`, engine id `emitter`, label "Radiator / underfloor model" (constants only; not registered).
- **Reused from `predictor_v4` (imported, not edited):** the sample / input / thermostat / forecast / openness types, `samples_from_chart_log`, `learn_thermostat_detail`, `learn_forecast_correction`, `learn_openness`, the anchor problem `_Problem`, `run_state_at`, `grid_steps`, and the control-node and `ca_line` helpers a later phase needs.
- **Deliberate duplication:** the Levenberg-Marquardt loop is a copy of the core of `predictor_v4._fit_problem` (which hard-codes `HOUSE_KEYS`). Fold the two into one parametrised routine when the model is promoted.
- **Phase 0 limits:** primary node only (no extra sensor nodes, no display nodes), no season carry, no warm start.

## Model

15-minute steps, `dt` in hours, inputs of the step ending at each grid point:

```
alpha = exp(-dt / tau_e)                          exact discretisation: stable for any tau_e
beta  = (tau_e / dt) * (1 - alpha)                weight of E in the step's MEAN emitter output
Ebar  = beta * E + (1 - beta) * q_h * u_heat      mean emitter output over the step (F/h): what warms the room
E'    = alpha * E + (1 - alpha) * q_h * u_heat    emitter state at the end of the step
dH    = leak*(out - H) + c_hm*(M - H) + s*sun + Ebar - q_c*u_cool
dM    = c_mh*(H - M)                              hidden thermal mass, as v4
```

`leak`, `sun`, the hidden-mass node and every other parameter are v4's. Cooling stays direct into the room air.

**Mean, not end value.** The approved plan wrote `E'` in `dH`. With the end value the heat reaches the room half a step early and a 1-minute-resolution plant with `tau_e` = 0.25 / 0.5 / 1 / 2 h was fitted as 0.49 / 0.97 / 1.44 / 2.31 h. With the step mean (exact for a duty that is constant within the step) the 0.25 / 1 / 2 h plants are fitted as 0.23 / 0.99 / 2.06 h and `a_o` within 5 %. `tau_e` -> 0 makes `alpha` and `beta` 0, so `Ebar = q_h * u_heat` and the arithmetic is v4's.

**Parameters** are v4's house set plus `tau_e`. `tau_e` is fitted in log scale inside the Levenberg-Marquardt loop with two starts (0.5 h cold; 2 h from the first start's house) and the lower cost wins. Bounds default to `TAU_E_BOUNDS = (0.05, 3.0)` h (radiator); `fit(..., tau_bounds=TAU_E_BOUNDS_SLOW)` allows up to 8 h (underfloor / storage; phase 4 adds per-type priors). The stored model keeps its bounds.

**Anchor state.** Fit anchors need the emitter state at the anchor: it is filtered from the recorded heating duty with the candidate `tau_e` and `q_h` (like the hidden-mass filter) and restarts cold after a gap. Live use calls `step_emitter` once per 15-minute sample.

**Thermostat emulator (forecasts).** While heating it runs at FULL duty until the reading reaches the stop point; the overshoot after the stop then comes from `E`. v4's partial-duty landing (`need`) assumes the heat reaches the air at once and is not used for heating. Cooling keeps v4's landing rule (counting the heat the emitter is still releasing). The stop offset (and start offset) are recalibrated on this model's own grid: stop offsets -2.0 to +1.0 F, then start offsets, by closed-loop rollout error on the training anchors. A 15-minute full-duty step can end past the stop point, so the calibrated stop offset is usually negative.

**Confidence.** The same gates as v4 for the primary node: under 3 days `none`; no 10 % skill over "no change" at 4 h `none`; under 10 days, heating not observed or too few accepted heating starts `low`; else `ok`. `predict()` returns `None` at `none`.

**Cost.** A fit on 30 days of 15-minute data takes about 1.6-2.4 times a v4 fit on the same synthetic data (measured on a loaded shared container, `min` of 3 runs: v4 0.7-0.9 s, emitter 1.2-1.6 s; one forced-air plant 2.3). The extra is the second `tau_e` start, a thinned `tau_e = 0` reference fit and the heat-only calibration; the fit's inner loop is a lean replay rollout.

## Evidence

`emitter_evidence(model)` returns `tau_e_h`, `cost_cut`, `post_stop_rise_min`, `post_stop_runs` and `suggest`.

- `cost_cut`: share of the fit cost removed against the model's own `tau_e = 0` fit (`fit["cost_cut"]`; both searched from the same optimum on every second training anchor).
- `post_stop_rise_min`: median minutes the room keeps warming after a heating run stops (first peak within 2 h, at least 0.1 F above the last heated reading; `None` below 5 runs). About 0-15 min on a forced-air home, 15-60 on a radiator or underfloor home.
- `suggest`: `tau_e` above 0.3 h AND `cost_cut` at least 5 % AND confidence not `none`. Suggest-only: nothing applies it.

In the tests a forced-air plant collapses `tau_e` toward the 0.05 h lower bound with a cost cut under 0.2 % and `suggest` False.

## Offline scoring

`tools/predict_backtest.py --engine emitter` (default `--engine v4` is the report as before). Each test week the emitter model is fitted on the same training rows as v4, strictly before the week (the leak guard applies), and scored at each anchor beside v4 and "no change" on the same inputs: the same forecast, setpoints, planned windows and in-progress run. A second table lists, per sensor, season and lead, `n`, no-change, v4 and emitter MAE, the delta and the emitter bias over the SAME anchors, then each week's `tau_e` and evidence. The DP-8 gate, `--publish` and the published JSON are unchanged. The emitter model has no sleep node, so it is scored on `_ca` outside the sleep window and on the primary sensor.

## Phases

| Phase | Content | State |
|---|---|---|
| 0 | `predictor_emitter.py`, evidence helper, backtest `--engine emitter`, tests, this spec. Unregistered. | this change (0.9.106) |
| 1 | Run the backtest on real radiator / underfloor homes; settle the promotion numbers. | planned |
| 2 | Shadow fit and scoring next to v4 (no decisions). | planned |
| 3 | Register the engine, suggest it from `emitter_evidence`, owner opt-in per zone. | planned |
| 4 | Per-emitter-type priors (radiator / underfloor / storage) and bounds. | planned |

Each later phase is a separate decision; this document does not approve it.

## Promotion criteria

The emitter model may become selectable for a zone only when, over at least 14 heating days of walk-forward scoring on that zone:

1. its MAE at 1, 4 and 12 h is at least 0.05 F below v4's at each lead;
2. its bias in the 2 hours after a heating start and in the 2 hours after a heating stop is at least halved against v4's;
3. forced-air zones in the same data set show no `tau_e` evidence (`suggest` False).

## Tests

`tests/test_predictor_emitter.py`: `tau_e` = 0 equals `predictor_v4.rollout` (replay and cooling emulation, to 1e-12); `tau_e` recovery on closed-loop plants of 0.25-2 h with noise and 0.1 C rounding, and 4 h with the slow bounds; v4's `a_o` under-estimate and slow first-hour warm-up on the same plant (idealised fixed 473-minute daily run, 30 days); a forced-air plant giving no evidence; emulator overshoot after the stop; walk-forward 1/4/12 h MAE against v4; round trip, malformed input, determinism; the backtest option end to end.
