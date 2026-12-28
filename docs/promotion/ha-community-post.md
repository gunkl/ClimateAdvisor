# HA Community Forum draft — "Share your Projects" category

**Where to post:** https://community.home-assistant.io/c/projects/9 → New Topic

**Suggested title:**
Climate Advisor — weather-aware, learning HVAC automation (now in the HACS default store)

**Suggested body:**

---

Hi all — I've been building **Climate Advisor**, a custom integration that manages your HVAC based on weather forecasts, occupancy, and door/window sensors, and learns from how you actually use your home over time. It's now in the **HACS default store**, so you can install it by searching HACS directly — no custom repository needed.

**What it does:**

- Pulls tomorrow's forecast every morning, classifies the day (hot/warm/mild/cool/cold), and picks an HVAC strategy — pre-cooling on hot days, natural ventilation windows on mild days, pre-heating ahead of a cold snap, etc.
- Tracks occupancy (home/away/vacation/guest) and applies setback temperatures automatically. You choose how long it waits after everyone leaves.
- Supports whole-house fan and HVAC fan-only ventilation, coordinated with an economizer two-phase cooling strategy (cool with AC, maintain with free ventilation).
- Builds a physics-based thermal model of your house from real HVAC/ventilation/solar behavior — not fixed rate-of-change numbers — so predictions get more accurate the longer it runs.
- Balances your rooms: each room gets its own target, the rooms that matter steer the thermostat, and it tells you which register to open or close.
- Follows your week: comfort periods, wake-up and bedtime from your Home Assistant schedules, shown as a calendar on any dashboard. Say when you'll be back, and it warms or cools the empty house ahead of time.
- Saves more while you're out or power is expensive: turns heating or cooling down or off while away and during high-cost hours, and steps in at the lowest and highest temperatures you call safe. While you're out, a heat pump or AC can also be really off and restart only when the house gets too cold or too hot (this needs Home Assistant running).
- Follows your real electricity prices: high-cost hours can come from Nord Pool, Tibber, EMHASS, your PG&E plan or a calendar, and the house is warmed or cooled ahead of each one.
- Shows how long your heating, cooling and fan ran today, with ready-to-copy examples that turn it into today's and this month's cost.
- Works with radiators and underfloor heating: it learns how long the stored heat keeps warming each room and times the bedtime turn-down for it.
- Suits a single room heater (gas wall heater, pellet stove), and tells a heat pump, boiler or valve that turns up and down how much heat the house needs right now.
- Works with a fireplace or wood stove, a ventilator (ERV/HRV), two thermostats in one zone (for example a boiler and a heat-pump split), and rooms with their own mini-split.
- Sends a daily briefing (email/notification) explaining *why* it's doing what it's doing, plus a dashboard with prediction-vs-actual charts, and Rooms and Schedule cards for any dashboard.
- Ask Home Assistant's assistant about it by voice or chat: today's plan, why the heat is off, how long the heating ran today, when the next expensive hours are, whether to run the whole-house fan, how to set up a feature, which registers to adjust.
- Optional AI Investigator writes reports through the AI provider you already use in Home Assistant (OpenAI, Google, Anthropic, Ollama and others).

**Screenshots:**

*(attach docs/screenshots/forecast_3d.png, docs/screenshots/status.png, docs/screenshots/forecast_24h.png, docs/screenshots/ai.png, docs/screenshots/rooms.png, docs/screenshots/schedule.png and docs/screenshots/assistant.gif when posting — the forum's image uploader is used at post time, these aren't hosted anywhere yet)*

**Install:**

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=gunkl&repository=ClimateAdvisor&category=integration)

Or: Settings → Marketplace (Home Assistant 2026.11 and newer) or HACS → search "Climate Advisor" → install.

**Links:**

- Repo: https://github.com/gunkl/ClimateAdvisor
- Issues/feature requests: https://github.com/gunkl/ClimateAdvisor/issues

Would love feedback, especially from anyone with a different climate/HVAC setup than mine (I've been developing against my own home, so multi-zone and heat-pump-only setups are areas I'm actively looking to validate).

---

**Notes for posting:**
- Forum requires a HA Community account (David likely already has one from prior HA use).
- Attach real screenshots at post time — the placeholders above are file references only.
- Consider cross-linking this thread from the GitHub README once posted (a "Discuss on the HA Community Forum" link).
