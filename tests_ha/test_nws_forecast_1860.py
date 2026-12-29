"""Real-HA tests for Issue #1860: a weather service with no daily forecast (the National Weather Service).

Occupant story (#1859): with the National Weather Service as the weather entity, Climate Advisor never had a forecast
for today or tomorrow and planned each day from the current outdoor temperature. Home Assistant's NWS integration
offers only hourly and twice-daily forecasts (``homeassistant/components/nws/weather.py``), so the daily request was
refused. Here the house's real weather entity is made to offer exactly what NWS offers, and Home Assistant's own
``weather.get_forecasts`` service answers (and refuses ``daily``). Prove a test is not vacuous with
``scripts/revert_proof.py``.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.components.weather import Forecast, WeatherEntityFeature
from homeassistant.config_entries import SOURCE_RECONFIGURE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from tests_ha.house.builder import CA_DOMAIN, CLIMATE_ENTITY

pytestmark = pytest.mark.house

DAY_HIGH_F = 88.0
NIGHT_LOW_F = 33.0


def _nws_like(house) -> None:
    """The house's weather entity offers what NWS offers: hourly and twice-daily, no daily."""
    weather = house.weather

    async def _twice_daily() -> list[Forecast]:
        today = dt_util.start_of_local_day()
        out: list[Forecast] = []
        for d in range(3):
            day = today + timedelta(days=d)
            out.append(
                Forecast(
                    datetime=(day + timedelta(hours=6)).isoformat(),
                    is_daytime=True,
                    native_temperature=DAY_HIGH_F + d,
                    condition="sunny",
                )
            )
            out.append(
                Forecast(
                    datetime=(day + timedelta(hours=18)).isoformat(),
                    is_daytime=False,
                    native_temperature=NIGHT_LOW_F + d,
                    condition="clear-night",
                )
            )
        return out

    weather._attr_supported_features = WeatherEntityFeature.FORECAST_HOURLY | WeatherEntityFeature.FORECAST_TWICE_DAILY
    weather.async_forecast_twice_daily = _twice_daily
    weather.async_write_ha_state()


def test_the_feature_bits_are_home_assistants() -> None:
    from custom_components.climate_advisor import forecast_source as fs

    assert fs.FEATURE_FORECAST_DAILY == WeatherEntityFeature.FORECAST_DAILY
    assert fs.FEATURE_FORECAST_HOURLY == WeatherEntityFeature.FORECAST_HOURLY
    assert fs.FEATURE_FORECAST_TWICE_DAILY == WeatherEntityFeature.FORECAST_TWICE_DAILY


async def test_nws_today_and_tomorrow_come_from_the_twice_daily_forecast(make_house) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0, high_f=66.0, low_f=50.0)
    _nws_like(house)
    coord = house.coordinator
    snap = await coord.weather.async_snapshot()
    assert snap is not None
    assert (snap.today_high, snap.today_low) == (DAY_HIGH_F, NIGHT_LOW_F)
    assert (snap.tomorrow_high, snap.tomorrow_low) == (DAY_HIGH_F + 1, NIGHT_LOW_F + 1)
    from custom_components.climate_advisor.forecast_source import daily_entry_date

    assert daily_entry_date(coord.weather.daily[0]) == dt_util.now().date()
    issue = ir.async_get(house.hass).async_get_issue(CA_DOMAIN, f"weather_no_forecast_{house.ca_entry.entry_id}")
    assert issue is None


async def test_a_weather_service_with_no_forecast_raises_a_repairs_notice_until_it_has_one(make_house) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    issue_id = f"weather_no_forecast_{house.ca_entry.entry_id}"
    registry = ir.async_get(house.hass)
    house.weather._attr_supported_features = WeatherEntityFeature(0)
    house.weather.async_write_ha_state()
    await house.coordinator.weather.async_snapshot()
    issue = registry.async_get_issue(CA_DOMAIN, issue_id)
    assert issue is not None and issue.translation_key == "weather_no_forecast"
    _nws_like(house)
    await house.coordinator.weather.async_snapshot()
    assert registry.async_get_issue(CA_DOMAIN, issue_id) is None


async def test_reconfigure_warns_once_about_a_weather_service_with_no_forecast(make_house) -> None:
    from homeassistant.components.weather.const import DATA_COMPONENT

    from tests_ha.house.weather import HouseWeather

    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    hass, entry = house.hass, house.ca_entry
    bare = type(
        "BareWeather",
        (HouseWeather,),
        {"_attr_unique_id": "ca_bare", "_attr_name": "Bare", "_attr_supported_features": WeatherEntityFeature(0)},
    )
    await hass.data[DATA_COMPONENT].async_add_entities([bare("weather.bare")])
    result = await hass.config_entries.flow.async_init(
        CA_DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    core = {"weather_entity": "weather.bare", "climate_entity": CLIMATE_ENTITY, "notify_service": "notify.notify"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], core)
    assert result["type"] is FlowResultType.FORM, result
    assert result["errors"] == {"weather_entity": "weather_no_forecast_warning"}
    shown = {str(k): (k.description or {}).get("suggested_value") for k in result["data_schema"].schema}
    assert shown["weather_entity"] == "weather.bare"  # the re-shown form keeps what was chosen
    result = await hass.config_entries.flow.async_configure(result["flow_id"], core)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful", result
    await house._drain()
    assert entry.data["weather_entity"] == "weather.bare"
