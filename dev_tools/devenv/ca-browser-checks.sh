#!/usr/bin/env bash
# The browser checks of validate.yml ("Rooms tooltip layout and dashboard file version checks"), run from the repo root.
# playwright-core drives the image's Google Chrome; the module is installed into the cache volume, as CI does into
# $RUNNER_TEMP/pw.
set -euo pipefail
pw="${HOME}/.cache/pw"
npm install --prefix "$pw" --no-save --no-audit --no-fund "playwright-core@${PLAYWRIGHT_CORE_VERSION:?}"
export CA_CHROME="$(command -v google-chrome)" NODE_PATH="$pw/node_modules"
node tests/rooms_tooltip_1930.cjs
node tests/page_versions_1934.cjs
node tests/status_card_links_1939.cjs
node tests/week_view_2004.cjs
node tests/settings_periods_2004.cjs
