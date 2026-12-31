"""``time_utils.aware_le`` (#2153): forecast hours and "now" compare even when only one of them carries a timezone."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.time_utils import aware_le

_LOCAL = datetime(2026, 7, 13, 14, 0)  # naive: read as local time


@pytest.mark.parametrize("minutes, expected", [(-1, False), (0, True), (1, True)])
def test_two_datetimes_of_the_same_kind(minutes: int, expected: bool) -> None:
    later = timedelta(minutes=minutes)
    assert aware_le(_LOCAL, _LOCAL + later) is expected
    aware = datetime(2026, 7, 13, 14, 0, tzinfo=UTC)
    assert aware_le(aware, aware + later) is expected


@pytest.mark.parametrize("minutes, expected", [(-1, False), (0, True), (1, True)])
def test_a_naive_one_is_read_as_local_time(minutes: int, expected: bool) -> None:
    aware = dt_util.as_utc(_LOCAL) + timedelta(minutes=minutes)
    assert aware_le(_LOCAL, aware) is expected
    assert aware_le(aware, _LOCAL) is (minutes <= 0)
