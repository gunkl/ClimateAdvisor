"""The README screenshots' data (tools/docs_screenshots/payloads.py) is valid JSON and carries nothing from a real home.

payloads.py writes one API answer per file for the screenshot page; the nightly docs refresh publishes pictures made
from them. This runs it into a temporary folder and checks every file: valid JSON, the endpoints the screenshots need,
no location (a latitude or longitude other than 0), no e-mail address, no Home Assistant access token, and the zone is
the made-up "Main floor".
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "tools" / "docs_screenshots" / "payloads.py"
NEEDED = {
    "zones",
    "status",
    "settings_extra",
    "timeline",
    "night_strategy",
    "briefing",
    "chart_data.range-24h",
    "chart_data.range-3d",
    "chart_data.range-6h",
    "learning",
    "engines",
    "event_log.hours-2",
    "ai_status",
    "investigation_reports",
    "prediction_accuracy.lead-4h.range-24h",
    "rooms",
}
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")
TOKEN = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")  # a JWT, as Home Assistant's access tokens are


def _walk(node: Any, path: str = ""):
    """Every (key path, key, value) in a JSON document."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield f"{path}.{k}", k, v
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, f"{path}[{i}]")


def test_every_answer_is_valid_json_and_made_up(tmp_path: Path) -> None:
    run = subprocess.run(
        [sys.executable, str(SCRIPT), str(tmp_path)], cwd=REPO, capture_output=True, text=True, timeout=60, check=False
    )
    assert run.returncode == 0, run.stderr

    files = sorted(tmp_path.glob("*.json"))
    names = {f.stem for f in files}
    assert names >= NEEDED, f"missing answers: {sorted(NEEDED - names)}"
    assert len(files) == len(list(tmp_path.iterdir())), "only JSON files are written"

    for f in files:
        text = f.read_text(encoding="utf-8")
        body = json.loads(text)  # valid JSON
        assert not EMAIL.search(text), f"{f.name}: an e-mail address"
        assert not TOKEN.search(text), f"{f.name}: something that looks like an access token"
        for where, key, value in _walk(body):
            k = str(key).lower()
            if k in ("latitude", "longitude", "lat", "lon", "lng") and isinstance(value, (int, float)):
                assert value == 0, f"{f.name}{where}: a real-looking coordinate"
            assert k not in ("elevation", "home_location", "address"), f"{f.name}{where}: a location field"

    zones = json.loads((tmp_path / "zones.json").read_text(encoding="utf-8"))
    assert [z["title"] for z in zones["zones"]] == ["Main floor"]
    manifest = json.loads((REPO / "custom_components" / "climate_advisor" / "manifest.json").read_text("utf-8"))
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status["version"] == manifest["version"], "the version shown is the manifest's"
    rooms = json.loads((tmp_path / "rooms.json").read_text(encoding="utf-8"))
    assert sorted(r["name"] for r in rooms["rooms"]) == ["Bedroom", "Kitchen", "Living room", "Office"]
