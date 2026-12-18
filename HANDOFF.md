# Handoff: Climate Advisor, cloud session → local session (2026-12-18)

Repo: `gunkl/ClimateAdvisor`. `main` is at **1.0.58** (merge commit `62d37c811c3366f12550c41961531d7b05e911d2`).
This file is not committed; delete it once read.

## 1. Open problem: Rooms section error after updating to 1.0.58 (issue #1934)

**What the owner sees**, on the Analysis tab, during and after an HA restart:
> Rooms — Could not load the rooms: Cannot set properties of null (setting 'textContent')

A hard refresh did **not** fix it.

**What's known:**
- The message comes from the `catch` in `frontend/nd_rooms.js` `load()` (it shows `e.message`).
- In the 1.0.58 files, the only `textContent` assignment on that path is `st.textContent` in `ca_rooms_view.js` `injectStyles()`, and `st` comes from `createElement`, so it can't be null.
- The **pre-1.0.58** `nd_rooms.js` did `$('an-rooms-sub').textContent = ...`, plus `an-rooms-note` and `an-rooms-how`. Those elements no longer exist in the 1.0.58 `new_dashboard.html`. So the error matches the **new page running an old `nd_rooms.js`**.

**Unconfirmed:** why the old script is still served after a hard refresh. Candidates:
1. **The old file is still on disk.** Check `custom_components/climate_advisor/frontend/nd_rooms.js` on the HA box: does it contain `an-rooms-sub` (old) or `CARoomsView` (new)? Or open `http://<ha>:8123/climate_advisor/frontend/nd_rooms.js` in a browser tab.
2. **The browser or HA app still has a cached copy.** The panel is an iframe; a hard refresh of the HA page may not refetch the iframe's scripts. Try that URL plus a hard refresh in a plain browser tab, or a private window.
3. **HA's frontend service worker.** Unverified whether it caches `/climate_advisor/frontend/*`.

**Cause of the caching risk (confirmed in code):**
- `__init__.py` registers `StaticPathConfig(PANEL_URL="/climate_advisor/frontend", ..., cache_headers=False)`. With no Cache-Control, browsers cache heuristically.
- The panel opens `entry.html?v=<hash>`, but the hash (`_panel_asset_bytes`, `_PANEL_HASH_FILES`) only covers `entry.html`, `new_dashboard.html`, `i18n.js`, `intl-messageformat.iife.js` and `i18n/**/*.json`.
- `new_dashboard.html`, `prediction_accuracy.html` and `entry.html` load their scripts and `chart_v2.css` with no `?v=`.

**Fix in progress:** branch `fix/dashboard-script-versions` (version 1.0.59), by a builder that may still be running in the cloud session. It was told to push the branch when done; check whether `origin/fix/dashboard-script-versions` exists.
- Planned fix: the hash covers every frontend file; every local script and stylesheet on the three pages carries the page's `?v=`, since they're static pages, via a small inline loader that writes the tags in order; a test fails if a page loads a local file without it; a Playwright check.
- If the branch isn't there or is incomplete, redo it from that plan.
- If candidate 1 is the cause, this fix alone won't help: the install itself needs fixing.

## 2. Release not yet published

- The latest full release is v1.0.54. There are no pre-releases.
- The plan was a **v1.0.58 pre-release**. Given #1934, release **1.0.59** instead, once #1934 merges. Change the version in the title and add one line under Changes to note, e.g. "After an update the dashboard always loads its new files together".
- The owner runs the command; Claude can't create releases. Give the command with a bare filename assumed to be in the current folder, never a path and never inline notes. Example:
  `gh release create v1.0.59 --repo gunkl/ClimateAdvisor --target <merge sha> --prerelease --latest=false --title "v1.0.59 — New Rooms section, register advice from the time between heating runs, a Rooms card for any dashboard" --notes-file rel_v1.0.59.md`

Notes text, covering changes since v1.0.54 (written for 1.0.58):

```markdown
## What's new

- **A new Rooms section on the Analysis tab.** ([#1930](https://github.com/gunkl/ClimateAdvisor/issues/1930))
  - A 24-hour strip for each room shows when it was below, in or above its own target, with heating runs on top and a small meter for where it sits now.
  - Each room shows how far it sits from its target **between heating runs**, over 24 hours and 7 days, and how it compares with the main sensor while heating.
  - **Who is steering** the thermostat is marked on the room itself, including the bedroom sensor at night. Hover the Steering label to see why. A line under each strip shows when that room steered in the last 24 hours, red for warmer and blue for cooler.
  - Blower, damper and valve signals and the steering setup are in sections you open.
- **Register advice now uses the time between heating runs,** when the house spends most of its time, instead of the short heating runs. If a change would likely make the room too warm or too cold while the heat runs, a warning sign says so.
- **Rooms card for any dashboard.** Add **Climate Advisor rooms** from a dashboard's card picker and choose the zone. Nothing to install.
- **Warnings look the same everywhere:** a small triangle you hover or tap for the details, instead of large boxes. Banners that need you to act stay at the top.

## Changes to note

- **"Outside its target today"** is gone from the Rooms card. Each room's comfort demand sensor still has `minutes_outside_target`, which now counts only time the room was really outside its target.
- **New service** `climate_advisor.get_rooms` returns the Rooms data for a zone.
- **Who steered** is saved from this version on, so the steering line and steering hours fill in over the next days.
- **Going back to an older version** ignores the saved steering history, and register advice goes back to using the heating runs.
```

## 3. Recently completed (for context)

- **#1930, Rooms redesign:**
  - PR #1931 (1.0.56): saved `steer_by` on chart-log rows, between-runs advice, `steering_now`, and the `climate_advisor.get_rooms` service.
  - PR #1932 (1.0.57): the shared renderer `frontend/ca_rooms_view.js` and `frontend/ca_warn.js`, with `nd_rooms.js` now a thin wrapper.
  - PR #1933 (1.0.58): the dashboard card `frontend/ca_rooms_card.js` (`custom:climate-advisor-rooms-card`), auto-registered with `add_extra_js_url`.
  - The issue is closed. Neither the section nor the card has been tried in a real HA yet, apart from the error above.
  - Known gaps:
    - the damper "demand" tile shows the group reading, because the payload has no demand flag;
    - the 24 h "Learning" tooltip has no hours-needed figure;
    - there's no Steering pill when the main, remote or away sensor is steering.
- **#1928, PR #1929 (1.0.55):** the warning triangle (`ND.warnIcon` / `ND.warnMark`, now delegating to `CAWarn`). A `claude.md` rule and a test forbid new warning boxes.
- **CI:**
  - the Rooms tooltip layout check runs as its own node step, using playwright-core with the runner's Chrome;
  - unit tests run in 10 duration-balanced slices;
  - a coverage ratchet keeps per-module floors (e.g. `api.py` and `room_balance.py` at 100%).

## 4. Open issues not being worked on

- #1845: fan left on one blower with two thermostats.
- #1897: woodstove notifications too frequent.
- #1698 and #1856: waiting on their reporters.
- Ideas: #1910, #1917, #1847, #1627, #779.
- Feature requests to judge against the scope rules: #1886, #1855, #1822, #891, #1564, #1350.

## 5. The owner's standing rules (keep following)

- **No AI attribution anywhere on GitHub:** no Co-Authored-By, no session links, no "Generated with" footers in commits, PRs or comments. Commit as `David S. <gunkl@users.noreply.github.com>`.
- **Never cancel CI runs** unless told. Wait for a run's results before pushing more code.
- **Ask the owner only about permanent names:** stored data, entities, unique ids, services. Don't ask about API or dashboard field names, and don't send screenshots for review.
- **Releases:** the owner runs the commands. Notes are concise and jargon-free, and cover only changes since the last full release.
- **Never deploy.** The 195 golden scenarios are locked and must pass unchanged.
- **No version bump for CI-only or test-only changes;** everything else bumps the version.
- **Don't speculate** about device-side causes (e.g. ecobee settings) without evidence.
- **All dashboard warnings use the triangle pattern.** Tooltips float and never change layout.
- **Plain user-facing English.**
- **Post to GitHub (issues, comments) only when asked.**
- **Use CI for the full test suite;** run only related tests locally.
