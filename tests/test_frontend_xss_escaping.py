"""Security regression tests for HTML escaping in the Climate Advisor dashboards."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

_FRONTEND = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor" / "frontend"
_INDEX_HTML = (_FRONTEND / "index.html").read_text(encoding="utf-8")
_ND_ANALYSIS_JS = (_FRONTEND / "nd_analysis.js").read_text(encoding="utf-8")


def test_classic_dashboard_escape_html_escapes_all_five_html_characters() -> None:
    match = re.search(
        r"const _HTML_ESC = \{[^}]+\};\s*function escapeHtml\(text\)\s*\{[^}]+\}",
        _INDEX_HTML,
    )
    assert match is not None, "classic dashboard escapeHtml() must use the full [&<>\"'] escaper"
    snippet = match.group(0)
    assert "div.innerHTML" not in snippet
    for expected in ("'&': '&amp;'", "'<': '&lt;'", "'>': '&gt;'", "'\"': '&quot;'", "\"'\": '&#39;'"):
        assert expected in snippet
    assert "/[&<>\"']/g" in snippet

    node = shutil.which("node")
    if node:
        script = (
            snippet
            + "\nconst out = escapeHtml('<img src=\"x\" onerror=\\'alert(1)\\'> & test');"
            + "\nconsole.log(out);"
        )
        res = subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)
        assert res.stdout.strip() == "&lt;img src=&quot;x&quot; onerror=&#39;alert(1)&#39;&gt; &amp; test"


def test_classic_dashboard_has_no_unescaped_error_message_in_inner_html() -> None:
    unescaped = re.findall(r"innerHTML\s*=[^;]*\+\s*e\.message\b", _INDEX_HTML)
    assert unescaped == []


def test_issue_url_requires_https_scheme_before_rendering_anchor() -> None:
    assert "/^https:\\/\\//i.test(issueUrl)" in _INDEX_HTML
    assert "/^https:\\/\\//i.test(iu)" in _ND_ANALYSIS_JS
