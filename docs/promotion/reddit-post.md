# r/homeassistant draft — "Show and Tell" flair

**Where to post:** https://reddit.com/r/homeassistant → New Post → flair "Show and Tell"

**Suggested title:**
Climate Advisor — weather + occupancy aware HVAC automation with a self-learning thermal model (now in HACS default store)

**Suggested body:**

---

Built a custom integration over the past several months that automates HVAC based on weather forecast, occupancy, and door/window state, and learns your house's actual thermal behavior instead of using fixed rate-of-change assumptions.

**Highlights:**

- Classifies each day (hot/warm/mild/cool/cold) from the forecast and picks a strategy — pre-cool before a hot day, natural ventilation on mild days, pre-heat before a cold snap
- Occupancy-aware setbacks (home/away/vacation/guest), or heating off while nobody is home, stepping in at the temperatures you call safe. A heat pump or AC can also be really off and restart only when the house gets too cold or too hot (this needs Home Assistant running)
- Follows your week: comfort periods and a different wake-up and bedtime each day from your Home Assistant schedules, shown as a calendar. Say when you'll be back and it warms or cools the empty house ahead of time
- Time-of-use: pre-heats or pre-cools before high-cost hours, then lowers or turns off heating and cooling during them. The hours can be fixed, or come from Nord Pool, Tibber, EMHASS, your PG&E plan or a calendar
- Heating, cooling and fan runtime today per zone, with copy-ready examples for your daily and monthly cost
- Whole-house fan + HVAC fan-only ventilation support, with an economizer strategy (AC for the initial cool-down, free ventilation to maintain)
- Physics-based thermal model built from your actual HVAC/ventilation/solar behavior via regression — gets more accurate the longer it runs, works even without HVAC cycles (passive decay observations alone can seed it)
- Room balancing: per-room targets, the rooms that matter steer the thermostat, and advice on which register to adjust
- Radiators and underfloor heating: learns how long the stored heat keeps warming the room after the boiler stops
- Single room heaters, fireplace/wood stove, ERV/HRV, two-thermostat zones and rooms with their own mini-split linked to the main zone
- Daily briefing explaining *why*, not just what — plus a dashboard with prediction-vs-actual charts
- Ask Home Assistant's assistant about it: today's plan, why the heat is off, how long the heating ran today, when the next expensive hours are, how to set up a feature
- Optional "AI Investigator" that writes reports through whichever AI provider you already use in Home Assistant

Now in the **HACS default store** — no custom repository step, just search "Climate Advisor" in HACS, or in Settings → Marketplace on Home Assistant 2026.11 and newer.

[screenshots: forecast_3d.png / status.png attached]

GitHub: https://github.com/gunkl/ClimateAdvisor

Happy to answer questions — especially interested in feedback from multi-zone or heat-pump-only setups since I've mainly been developing/testing against my own single-zone home.

---

**Notes for posting:**
- Attach 1-2 screenshots directly to the Reddit post (Reddit's own image uploader, not a GitHub link) — Reddit posts with native images get more engagement than link posts.
- r/homeassistant's rules generally require accounts to have some karma/age before "Show and Tell" posts land well — check current sub rules before posting.
- Keep it shorter than the forum version; Reddit rewards scannable posts.
