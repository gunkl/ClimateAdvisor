"""Issue #1934: after an update the dashboard must load its new files together.

Occupant: after updating to 1.0.58 and restarting Home Assistant, the Analysis tab's Rooms section showed "Could not
load the rooms: Cannot set properties of null (setting 'textContent')", and a hard refresh did not fix it. The panel
opened ``entry.html?v=<hash>``, but the pages loaded their scripts with bare ``src="nd_rooms.js"`` and the hash covered
only a few files: the browser ran the new page with the ``nd_rooms.js`` it had cached before the update.

These checks fail if any page loads a local script, stylesheet or translation file without the page's version, or if
the version stops changing when any frontend file changes. The browser check is tests/page_versions_1934.cjs.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from custom_components.climate_advisor import _panel_asset_hash

ROOT = Path(__file__).resolve().parent.parent
FE = ROOT / "custom_components" / "climate_advisor" / "frontend"
PAGES = sorted(FE.glob("*.html"))
LOADED_PAGES = [p for p in PAGES if p.name != "index.html"]  # index.html only forwards (no script, no stylesheet)

# The one loader every page carries: it reads ?v= and writes each local tag with it, in place and in order.
LOADER = """<script>
(function () {
  var m = /[?&]v=([\\w.-]{1,64})(?=&|$)/.exec(location.search), v = m ? m[1] : '';
  // v goes into the written tags unescaped, so only letters, digits, '_', '.' and '-' are taken (else no version).
  // A page or file address with this page's version added to its query (before any #hash); unchanged without a version
  function url(path) {
    if (!v) return path;
    var i = path.indexOf('#'), h = i < 0 ? '' : path.slice(i);
    path = i < 0 ? path : path.slice(0, i);
    return path + (path.indexOf('?') < 0 ? '?' : '&') + 'v=' + encodeURIComponent(v) + h;
  }
  // document.write only while the page is still being parsed: called later it would wipe the page, so it refuses
  function write(tag) {
    if (document.readyState !== 'loading') throw new Error('CAPage: files load only while the page is parsed');
    document.write(tag);
  }
  window.CAPage = {
    v: v,
    url: url,
    script: function (name) { write('<script src="' + url(name) + '"><\\/script>'); },
    style: function (name) { write('<link rel="stylesheet" href="' + url(name) + '">'); }
  };
})();
</script>"""

_SCRIPT_TAG = re.compile(r"<script\b(?P<attrs>[^>]*)>", re.I)
_LINK_TAG = re.compile(r"<link\b(?P<attrs>[^>]*)>", re.I)
_SRC = re.compile(r"\bsrc\s*=", re.I)
_HREF = re.compile(r"\bhref\s*=\s*[\"']?(?P<url>[^\"'\s>]*)", re.I)
_CAPAGE_LOAD = re.compile(r"<script>CAPage\.(?:script|style)\('(?P<name>[^']+)'\);</script>")


def _without_comments(html: str) -> str:
    return re.sub(r"<!--.*?-->", "", html, flags=re.S)


def _local_tag_offenders(html: str) -> list[str]:
    """Every <script src> and <link href> tag of a page (local or not: the pages load nothing from outside)."""
    html = _without_comments(html).replace(LOADER, "")  # the loader's own document.write tags carry the version
    bad = [m.group(0) for m in _SCRIPT_TAG.finditer(html) if _SRC.search(m.group("attrs"))]
    bad += [m.group(0) for m in _LINK_TAG.finditer(html) if _HREF.search(m.group("attrs"))]
    return bad


@pytest.mark.parametrize("page", LOADED_PAGES, ids=lambda p: p.name)
def test_every_local_script_and_stylesheet_carries_the_page_version(page: Path):
    html = page.read_text(encoding="utf-8")
    assert not _local_tag_offenders(html), f"{page.name} loads a file without ?v=: {_local_tag_offenders(html)}"
    assert html.count(LOADER) == 1, f"{page.name}: the CAPage loader is missing or changed"
    loads = [m.group("name") for m in _CAPAGE_LOAD.finditer(html)]
    assert loads, page.name
    for name in loads:
        assert (FE / name).is_file(), (page.name, name)
    # the loader comes before the first file it loads
    first = _CAPAGE_LOAD.search(html).start()
    assert html.index(LOADER) < first, page.name


@pytest.mark.parametrize("page", LOADED_PAGES, ids=lambda p: p.name)
def test_every_catalog_fetch_carries_the_page_version(page: Path):
    html = page.read_text(encoding="utf-8")
    inits = re.findall(r"CAI18N\.init\(\{[^)]*\}\)", html)
    assert inits, page.name
    for call in inits:
        assert "version: CAPage.v" in call, (page.name, call)


def test_the_i18n_runtime_adds_the_version_to_every_catalog_address():
    js = (FE / "i18n.js").read_text(encoding="utf-8")
    assert js.count("root.fetch(") == 1 and "root.fetch(versioned(url)" in js
    assert "if (opts.version != null) state.version = String(opts.version);" in js
    # without an explicit version a page's own CAPage.v is used, and a later init() (the status language) keeps it
    assert "else if (!state.version && root.CAPage && root.CAPage.v) state.version = String(root.CAPage.v);" in js


def test_the_rooms_card_loads_its_files_and_catalogs_with_its_own_version():
    js = (FE / "ca_rooms_card.js").read_text(encoding="utf-8")
    assert "var VERSION = SELF.searchParams.get('v') || '';" in js
    assert "return BASE + name + (VERSION ? '?v=' + encodeURIComponent(VERSION) : '');" in js
    assert "s.src = fileUrl(name);" in js and js.count(".src =") == 1
    assert re.search(r"CAI18N\.init\(\{[^;]*version: VERSION \}\)", js)


# A static link to another page is the no-script fallback; the page's own script points it at CAPage.url(...).
_REWIRED_LINKS = {
    "entry.html": {"open-link": "var a = document.getElementById('open-link'); if (a) a.href = target;"},
    "new_dashboard.html": {"dbg-bt-link": "$('dbg-bt-link').href = btHref();"},  # in nd_debug.js
    "prediction_accuracy.html": {"back-link": "$('back-link').href = CAPage.url('entry.html');"},
}


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_link_to_another_page_carries_the_version(page: Path):
    html = _without_comments(page.read_text(encoding="utf-8"))
    html = re.sub(r"<noscript>.*?</noscript>", "", html, flags=re.S)  # without scripts nothing is loaded at all
    code = html + (FE / "nd_debug.js").read_text(encoding="utf-8")
    for m in re.finditer(r"<a\b[^>]*\bhref=\"(?P<url>[\w-]+\.html[^\"]*)\"[^>]*>", html):
        ident = re.search(r"\bid=\"([^\"]+)\"", m.group(0))
        wired = _REWIRED_LINKS.get(page.name, {})
        assert ident and ident.group(1) in wired, f"{page.name}: link without the version: {m.group(0)}"
        assert wired[ident.group(1)] in code, f"{page.name}: {ident.group(1)} is never given the version"
    if page.name == "index.html":  # forwards with its whole query, ?v= included
        assert "location.replace('entry.html' + location.search + location.hash)" in html


def test_the_loader_refuses_to_write_after_parsing_and_keeps_v_strict():
    assert "if (document.readyState !== 'loading') throw new Error(" in LOADER
    # strict pattern, and encoded again where it is written (CodeQL js/xss)
    assert "/[?&]v=([\\w.-]{1,64})(?=&|$)/" in LOADER
    assert "encodeURIComponent(v)" in LOADER


def test_local_fetches_and_page_links_in_scripts_carry_the_version():
    """A fetch of a file in this folder, or a link to another page, keeps the page's version."""
    for path in sorted(FE.glob("*.js")):
        if path.name.endswith(".min.js") or path.name == "intl-messageformat.iife.js":
            continue
        js = path.read_text(encoding="utf-8")
        for m in re.finditer(r"\bfetch\(\s*(['\"])(?P<url>[^'\"]*)\1", js):
            assert m.group("url").startswith("/api/"), f"{path.name}: fetch('{m.group('url')}') has no version"
        for m in re.finditer(r"\.href\s*=\s*'[\w-]+\.html", js):
            raise AssertionError(f"{path.name}: page link without the version: {m.group(0)}")
        for m in re.finditer(r"<a href=\"[\w-]+\.html", js):
            raise AssertionError(f"{path.name}: page link without the version: {m.group(0)}")
    status = (FE / "nd_status.js").read_text(encoding="utf-8")
    assert "window.CAPage.url('nd_night_sample.json')" in status
    debug = (FE / "nd_debug.js").read_text(encoding="utf-8")
    assert "return window.CAPage ? window.CAPage.url(p) : p;" in debug and "this.href = btHref();" in debug
    entry = (FE / "entry.html").read_text(encoding="utf-8")
    assert "var target = 'new_dashboard.html' + carryQuery(location.search)" in entry  # carries ?v= on
    pa = (FE / "prediction_accuracy.html").read_text(encoding="utf-8")
    assert "$('back-link').href = CAPage.url('entry.html');" in pa


def test_the_browser_check_runs_in_ci():
    wf = (ROOT / ".github" / "workflows" / "validate.yml").read_text(encoding="utf-8")
    assert "node tests/page_versions_1934.cjs" in wf


def test_a_bare_script_tag_is_caught():
    """The check above would have caught #1934: the 1.0.58 page with one bare tag fails it."""
    html = (FE / "new_dashboard.html").read_text(encoding="utf-8")
    assert not _local_tag_offenders(html)
    reverted = html.replace("<script>CAPage.script('nd_rooms.js');</script>", '<script src="nd_rooms.js"></script>')
    assert reverted != html
    assert _local_tag_offenders(reverted) == ['<script src="nd_rooms.js">']
    reverted = html.replace(
        "<script>CAPage.style('chart_v2.css');</script>", '<link rel="stylesheet" href="chart_v2.css">'
    )
    assert _local_tag_offenders(reverted) == ['<link rel="stylesheet" href="chart_v2.css">']


# ---- the panel version -------------------------------------------------------------------------------------------


@pytest.fixture
def frontend_copy(tmp_path: Path) -> Path:
    fe = tmp_path / "frontend"
    shutil.copytree(FE, fe)
    return fe


def test_the_version_changes_when_only_nd_rooms_js_changes(frontend_copy: Path):
    before = _panel_asset_hash(frontend_copy)
    assert before == _panel_asset_hash(FE)
    path = frontend_copy / "nd_rooms.js"
    path.write_bytes(path.read_bytes() + b"\n// changed\n")
    assert _panel_asset_hash(frontend_copy) != before


@pytest.mark.parametrize(
    "name", ["chart_v2.css", "ca_rooms_view.js", "pa_view.js", "nd_night_sample.json", "i18n/index.json"]
)
def test_the_version_changes_when_any_frontend_file_changes(frontend_copy: Path, name: str):
    before = _panel_asset_hash(frontend_copy)
    path = frontend_copy / name
    path.write_bytes(path.read_bytes() + b" ")
    assert _panel_asset_hash(frontend_copy) != before, name


def test_the_version_changes_when_a_file_is_added_or_renamed(frontend_copy: Path):
    before = _panel_asset_hash(frontend_copy)
    (frontend_copy / "nd_rooms.js").rename(frontend_copy / "nd_rooms2.js")
    renamed = _panel_asset_hash(frontend_copy)
    assert renamed != before
    (frontend_copy / "extra.js").write_text("", encoding="utf-8")
    assert _panel_asset_hash(frontend_copy) != renamed


def test_the_version_is_stable_across_runs():
    first = _panel_asset_hash(FE)
    assert re.fullmatch(r"[0-9a-f]{8}", first)
    assert _panel_asset_hash(FE) == first
    # a fresh interpreter (another Home Assistant start) gives the same version
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from pathlib import Path;"
        "from tools.sim_harness.ha_stubs import install_ha_stubs; install_ha_stubs();"
        "from custom_components.climate_advisor import _panel_asset_hash;"
        "print(_panel_asset_hash(Path(sys.argv[2])))"
    )
    out = subprocess.run([sys.executable, "-c", code, str(ROOT), str(FE)], capture_output=True, text=True, check=True)
    assert out.stdout.strip().splitlines()[-1] == first
