"""Regression test for Issue #925's second live-render bug, retargeted to the dashboard (Issue #1762).

`frontend/nd_analysis.js` has two places that must agree on the investigation report's section names: `SECTIONS`
(render order, with the English label) and `HEADER_MAP` (used by the live-streaming parser to recognize a `## HEADER`
line and attribute its content to a section key). When `## ACTIVITY SUMMARY` was restored as a real section, the header
map was missed, so every line streamed under that header was silently discarded (mapped to a `null` key) until the next
recognized header appeared. This test reads nd_analysis.js directly (no JS test harness exists in this repo) and asserts
every section key in `SECTIONS` has a header entry in `HEADER_MAP` -- the actual invariant that broke.
"""

from __future__ import annotations

import re
from pathlib import Path

_ND_ANALYSIS = (
    Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor" / "frontend" / "nd_analysis.js"
).read_text(encoding="utf-8")


def _extract_section_def_keys(text: str) -> set[str]:
    block_match = re.search(r"var SECTIONS\s*=\s*\[(.*?)\];", text, re.DOTALL)
    assert block_match, "SECTIONS not found in nd_analysis.js"
    return set(re.findall(r"key:\s*'([a-z_]+)'", block_match.group(1)))


def _extract_header_map_values(text: str) -> set[str]:
    block_match = re.search(r"var HEADER_MAP\s*=\s*\{(.*?)\};", text, re.DOTALL)
    assert block_match, "HEADER_MAP not found in nd_analysis.js"
    return set(re.findall(r":\s*'([a-z_]+)'", block_match.group(1)))


class TestInvestigationSectionMapsAgree:
    def test_every_section_def_key_has_a_header_map_entry(self):
        section_keys = _extract_section_def_keys(_ND_ANALYSIS)
        header_map_values = _extract_header_map_values(_ND_ANALYSIS)

        assert section_keys, "no section keys parsed"
        missing = section_keys - header_map_values
        assert not missing, (
            f"Section key(s) {missing} exist in SECTIONS but have no entry in HEADER_MAP -- their content will be "
            "silently dropped during live streaming (see Issue #925 follow-up)."
        )

    def test_activity_summary_specifically_is_mapped(self):
        """Direct regression check for the exact bug reported: ACTIVITY SUMMARY
        content wasn't rendering live until the Incongruities header appeared."""
        assert "'ACTIVITY SUMMARY': 'activity_summary'" in _ND_ANALYSIS
