"""Issue #1230 R1 lane D: static checks for the "Prediction accuracy" page.

The repo has no JS runtime or headless browser, so (like the other frontend tests) these read the
HTML/JS source and assert the invariants that matter: every control exists with its aria wiring,
the request URL is built from each control, empty/error states exist, units come from the
response, only bundled libraries load, and the dashboard links to the page.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "custom_components" / "climate_advisor" / "frontend"
# Issue #1497: the view (controls, chart, tiles, scorecard, auth, requests) is the shared pa_view.js, which the page
# and the new dashboard's Analysis tab both mount; the page adds its header. PAGE is the two together.
PAGE_HTML = (FRONTEND / "prediction_accuracy.html").read_text(encoding="utf-8")
VIEW = (FRONTEND / "pa_view.js").read_text(encoding="utf-8")
PAGE = PAGE_HTML + "\n" + VIEW
# Issue #1341: the view's words are catalog messages (area dashboard, dashboard.pa.*); the code calls T('key').
CAT = json.loads((FRONTEND / "i18n" / "dashboard" / "en.json").read_text(encoding="utf-8"))
CAT_TEXT = "\n".join(CAT.values())
ND_CORE = (FRONTEND / "nd_core.js").read_text(encoding="utf-8")
ND_ANALYSIS = (FRONTEND / "nd_analysis.js").read_text(encoding="utf-8")
CHART_JS = (FRONTEND / "chart_v2.js").read_text(encoding="utf-8")
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "prediction_accuracy_sample.json").read_text(encoding="utf-8"))


def _func(name: str) -> str:
    m = re.search(rf"  (?:async )?function {name}\(.*?\n  \}}\n", PAGE, re.DOTALL)
    if not m:  # one-line functions
        m = re.search(rf"  function {name}\(.*", PAGE)
    assert m, f"{name} not found"
    return m.group(0)


# ---- controls ----------------------------------------------------------------------------------


def test_control_groups_present_with_aria():
    assert re.search(r'role="group" aria-labelledby="lbl-sensor" id="grp-sensor"', PAGE), "grp-sensor"
    for gid, key, english in (
        ("grp-lead", "lead_group_aria", "How far ahead the prediction was made"),
        ("grp-range", "range_aria", "Time range"),
    ):
        assert re.search(rf"""role="group" aria-label="' \+ e\('{key}'\) \+ '" id="{gid}\"""", PAGE), gid
        assert CAT[f"dashboard.pa.{key}"] == english
    assert 'id="reset-zoom"' in PAGE and "Reset zoom" in PAGE + CAT_TEXT
    assert 'id="zone-select"' in PAGE


def test_buttons_are_real_buttons_with_aria_pressed():
    seg = _func("segButton")
    assert "createElement('button')" in seg
    assert "b.type = 'button'" in seg
    assert "aria-pressed" in seg
    assert "aria-label" in seg


def test_ranges_leads_and_scroll():
    assert "var RANGES = ['6h', '12h', '24h', '3d', '7d', '30d', '1y']" in PAGE
    assert "var LEADS = ['1h', '4h', '12h', '24h', '48h', '72h', '120h']" in PAGE
    assert "T('nav.back')" in PAGE and "T('nav.forward')" in PAGE
    assert CAT["dashboard.pa.nav.back"] == "Scroll back" and CAT["dashboard.pa.nav.forward"] == "Scroll forward"
    assert "\u2039" in PAGE and "\u203a" in PAGE
    scroll = _func("scroll")
    assert "S.before" in scroll and "toISOString" in scroll
    assert "S.before = null" in scroll  # snaps back to live


def test_sensor_group_is_ca_reading_plus_response_sensors():
    sl = _func("sensorList")
    assert "T('sensor.default_name')" in sl  # Issue #1400: the name the payload gives "_ca", once
    assert CAT["dashboard.pa.sensor.default_name"] == "Climate Advisor reading"
    assert "s.id !== CA_SENSOR" in sl
    assert "S.sensors" in sl
    assert "S.sensors = d.sensors" in PAGE
    assert "var CA_SENSOR = '_ca'" in PAGE


def test_v3_only_for_ca_reading():
    assert "S.sensor === CA_SENSOR" in _func("hasV3")
    assert 'id="legend-v3"' in PAGE
    assert "legend-v3').hidden = S.sensor !== CA_SENSOR" in PAGE


def test_zoom_and_hover_wiring():
    assert "drag: { enabled: true" in PAGE
    assert "pinch: { enabled: true }" in PAGE
    assert "resetZoom" in PAGE
    assert "onKey" in PAGE and "ArrowLeft" in PAGE and 'tabindex="0"' in PAGE
    assert 'id="hover"' in PAGE


def test_heat_strip_tiles_scorecard_and_seasons():
    assert "heat_runs" in PAGE and "Heat ran" in PAGE + CAT_TEXT
    for t in ("Standard model (v4) average miss", "v3 average miss", "Standard model (v4) runs warm or cold"):
        assert t in PAGE + CAT_TEXT
    assert "S.data.stats" in PAGE
    # DP-8 is information, never a gate: no ready / pass / fail language, the table only compares
    both = PAGE + CAT_TEXT
    assert 'id="gate-table"' in PAGE and "How each model has scored" in both
    assert "Ready to show v4" not in both and "Pass'" not in both and "'Fail'" not in both
    assert "Standard model (v4) beats v3" in both and "Standard model (v4) beats no change" in both
    assert "Settings, Prediction engine" in both  # which engine Status shows is the occupant's choice
    assert 'id="seasons-note"' in PAGE and "Seasons are scored apart" in both
    assert "must pass on its own" not in both
    assert "r.scored === false" in PAGE and "Not scored yet" in both


def test_tiles_lead_with_the_primary_engine_and_name_the_comparison_engine():
    tiles = _func("renderTiles")
    assert "S.data.primary_engine" in tiles and "S.data.shadow_engine" in tiles
    assert "T('tile.main_note'" in tiles and "main prediction on Status" in CAT["dashboard.pa.tile.main_note"]


# ---- request building --------------------------------------------------------------------------


def test_request_url_built_from_every_control():
    q = _func("buildQuery")
    for key in ("zone", "sensor", "lead", "range", "before"):
        assert f"p.set('{key}'" in q, key
    # zone and before are optional; sensor/lead/range are always sent
    assert "if (st.zone)" in q and "if (st.before)" in q
    assert "var API_PATH = '/api/climate_advisor/prediction_accuracy'" in PAGE
    assert "buildUrl(S)" in PAGE


def test_every_control_triggers_a_reload_with_correct_state():
    assert re.search(r"function pickSensor\(id\) \{ S\.sensor = id;.*load\(\)", PAGE)
    assert re.search(r"function pickLead\(l\) \{ S\.lead = l;.*load\(\)", PAGE)
    assert re.search(r"function pickRange\(r\) \{ S\.range = r; S\.before = null;.*load\(\)", PAGE)


def test_fixture_matches_contract_shape():
    for k in (
        "zone",
        "unit",
        "sensors",
        "lead",
        "range",
        "start",
        "end",
        "downsample",
        "points",
        "heat_runs",
        "stats",
        "model",
        "gate",
        "sensor",
        "gate_summary",
    ):
        assert k in FIXTURE, k
    assert FIXTURE["sensors"][0]["id"] == "_ca" and FIXTURE["sensor"] == "_ca"  # the endpoint lists `_ca` first
    assert {"live", "window_days", "passed", "scored", "total"} <= set(FIXTURE["gate_summary"])  # Issue #1492
    assert {"t", "actual", "v4", "v3"} <= set(FIXTURE["points"][0])
    assert {"n", "v4_mae", "v3_mae", "flat_mae", "v4_bias", "v3_bias"} <= set(FIXTURE["stats"])
    assert {"zone", "season", "lead", "v4", "v3", "flat", "bias", "pass", "scored"} <= set(FIXTURE["gate"][0])
    assert FIXTURE["stats"]["v4_mae"] < FIXTURE["stats"]["v3_mae"]


# ---- states, units, libraries, theming ---------------------------------------------------------


def test_empty_and_error_states():
    both = PAGE + CAT_TEXT
    assert "The Standard model has not been fitted yet; it fits nightly at 3:15" in both
    assert "isEmptyModel" in PAGE and "conf === 'none'" in PAGE
    assert "role', 'alert'" in PAGE and "Could not load prediction accuracy" in both
    assert "id = 'retry'" in PAGE


def test_units_come_from_response():
    assert "S.data.unit" in PAGE
    assert "isC()" in PAGE
    assert "BIAS_LIMIT_F * 5 / 9" in PAGE  # the +/-0.5 F limit shown as degrees C on Celsius installs
    assert FIXTURE["unit"] == "°F"


def test_only_bundled_libraries():
    srcs = re.findall(r"<script>CAPage\.script\('([^']+)'\);</script>", PAGE)
    assert sorted(srcs) == [
        "chart.umd.min.js",
        "chartjs-plugin-zoom.min.js",
        "hammer.min.js",
        "i18n.js",
        "intl-messageformat.iife.js",
        "pa_view.js",
    ]
    # Issue #1341: the FormatJS bundle, then the i18n runtime, load before every other script on the page
    assert srcs[:2] == ["intl-messageformat.iife.js", "i18n.js"]
    for other in set(srcs) - {"intl-messageformat.iife.js", "i18n.js"}:
        assert srcs.index(other) > srcs.index("i18n.js") > srcs.index("intl-messageformat.iife.js"), other
    for s in srcs:
        assert (FRONTEND / s).is_file()
    assert "http://" not in PAGE and "https://" not in PAGE
    # Issue #1934: the only <link> is the CAPage loader's versioned template (it loads no stylesheet on this page)
    assert not re.search(r"<link[^>]+href=(?!\"' \+ url\(name\))", PAGE)


def test_auth_matches_the_dashboard():
    for frag in ("home-assistant", "hassTokens", "refreshAccessToken", "resp.status === 401"):
        assert frag in PAGE and frag in ND_CORE, frag
    assert "'Authorization'" in PAGE


def test_responsive_and_theme():
    assert 'name="viewport"' in PAGE
    assert "prefers-color-scheme: dark" in PAGE
    assert "flex-wrap: wrap" in PAGE
    assert "overflow-x: hidden" in PAGE
    assert ":focus-visible" in PAGE


def _lum(h: str) -> float:
    h = h.lstrip("#")
    rgb = [int(h[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _ratio(a: str, b: str) -> float:
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _tokens(block: str) -> dict[str, str]:
    return dict(re.findall(r"--([a-z0-9]+):\s*(#[0-9a-fA-F]{6})", block))


def test_text_contrast_at_least_4_5():
    light = _tokens(re.search(r":root \{(.*?)\}", PAGE, re.DOTALL).group(1))
    dark = _tokens(re.search(r"prefers-color-scheme: dark\) \{\s*:root \{(.*?)\}", PAGE, re.DOTALL).group(1))
    for toks in (light, dark):
        for fg in ("ink", "ink2", "muted", "s1", "s2", "warn", "ok"):
            for bg in ("panel", "chip"):
                assert _ratio(toks[fg], toks[bg]) >= 4.5, (fg, bg, toks[fg], toks[bg])
        assert _ratio(toks["panel"], toks["ink"]) >= 4.5  # pressed button text on ink
        for fg in ("ink", "ink2", "muted"):
            assert _ratio(toks[fg], toks["bg"]) >= 4.5, fg


# ---- dashboard link ----------------------------------------------------------------------------


def test_dashboard_links_to_page_in_analysis_tab():
    # Analysis redesign: the Analysis tab draws the view in its "Prediction accuracy" row and links to no other page
    assert "prediction-accuracy-link" not in ND_ANALYSIS and "prediction_accuracy.html" not in ND_ANALYSIS
    assert "(preview)" not in PAGE and "today’s line" not in PAGE and "v4 (new)" not in PAGE  # Issue #1431
    # the chart key's "How each engine has scored" link, with the dashboard's ?v= (Issue #1934)
    assert "pageUrl('prediction_accuracy.html')" in CHART_JS
    assert "from=classic" not in PAGE_HTML + CHART_JS  # Issue #1762: no classic dashboard to go back to
    assert "index.html" not in PAGE_HTML


# ---- Issue #1431 -------------------------------------------------------------------------------


def test_engine_labels_follow_the_payload_roles():
    role = _func("engineRole")
    assert "d.primary_engine" in role and "d.shadow_engine" in role
    assert "'main'" in role and "'comparison'" in role  # the role is a code; the words are dashboard.pa.role.<code>
    assert CAT["dashboard.pa.role.main"] == "main engine" and CAT["dashboard.pa.role.comparison"] == "comparison"
    assert "legend-v4-name').textContent = engineName('v4')" in PAGE
    assert "legend-v3-name').textContent = engineName('v3')" in PAGE


def test_lines_break_at_swaps_and_real_gaps_only():
    line = _func("lineOf")
    assert "1.5 * expected" in line and "breaks[m]" in line
    assert "S.data.ca_swaps" in _func("swapMs") and "S.sensor !== CA_SENSOR" in _func("swapMs")
    assert "few ?" not in PAGE  # no more "dots on every point" switch


def test_explanation_and_no_v4_wording():
    ex = _func("renderExplain")
    assert "T('explain'" in ex
    assert "Each point is a past prediction" in CAT["dashboard.pa.explain"]
    assert "lone dots mean the predictions there are spaced out" in CAT["dashboard.pa.explain"]
    assert "The Standard model hasn’t learned this sensor yet" in CAT["dashboard.pa.sensor.why_no_v4"]


def test_sensor_buttons_without_data_are_labelled_or_disabled():
    av = _func("sensorAvail")
    assert "has_v4 === false" in av and "has_readings === false" in av
    assert "T('sensor.tag_no_v4')" in av and CAT["dashboard.pa.sensor.tag_no_v4"] == "no Standard model (v4) data yet"
    assert "#1422" not in CAT["dashboard.pa.sensor.why_no_v4"]
    assert "aria-disabled" in _func("renderControls")


# ---- Issue #1497 -------------------------------------------------------------------------------


def test_page_mounts_the_shared_view_and_keeps_its_own_header():
    """The page is its header (zone picker, Back to dashboard) around the shared view; the view's markup, styles and
    code live once, in pa_view.js."""
    assert PAGE_HTML.index("<script>CAPage.script('chartjs-plugin-zoom.min.js');") < PAGE_HTML.index(
        "<script>CAPage.script('pa_view.js');"
    )
    assert "CAPredictionAccuracy.mount($('pa-root'), { zone: zone, onZones: onZones })" in PAGE_HTML
    assert "CAPredictionAccuracy.setZone(ev.target.value)" in PAGE_HTML
    for header_id in ('id="zone-select"', 'id="zone-wrap"', 'id="back-link"'):
        assert header_id in PAGE_HTML and header_id not in VIEW, header_id
    # nothing of the view is left inline in the page
    for view_bit in (
        'id="pa-chart"',
        'id="gate-table"',
        "function renderTiles",
        "function authedFetch",
        ".tile {",
        "e('gate.footer')",  # the closing note, once
    ):
        assert view_bit not in PAGE_HTML and view_bit in VIEW, view_bit
    # the view's styles are scoped, so mounting it never restyles the dashboard around it
    css = re.search(r"var CSS = \[(.*?)\]\.join", VIEW, re.DOTALL).group(1)
    rules = re.findall(r"'([^']*)\{", css)
    assert rules and all(all(sel.strip().startswith(".pa-view") for sel in r.split(",")) for r in rules), rules
