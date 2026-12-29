"""ha_stubs — idempotent HA sys.modules stub installer.

This module is the single source of truth for the homeassistant.* mock layer.
Both ``tests/conftest.py`` and the sim_harness runtime call ``install_ha_stubs()``
so the two environments stay in sync automatically.

The function is idempotent: calling it multiple times is safe (each module is
only injected if it is not already present in sys.modules).
"""

from __future__ import annotations

import asyncio
import contextvars
import enum as _enum
import inspect
import os
import sys
import uuid
from typing import Any
from unittest.mock import MagicMock, NonCallableMock


def _make_mock_module(name: str) -> MagicMock:
    """Create a MagicMock that works as a module for 'from X import Y' statements."""
    mod = MagicMock()
    mod.__name__ = name
    mod.__path__ = []
    mod.__file__ = None
    mod.__spec__ = None
    mod.__loader__ = None
    mod.__package__ = name
    return mod


def _make_dt_module() -> Any:
    """Build the real, timezone-aware stand-in for ``homeassistant.util.dt`` (Issue #1186).

    Production binds ``from homeassistant.util import dt as dt_util``. When both
    ``homeassistant.util`` and ``homeassistant.util.dt`` were independent MagicMocks that
    resolved to two different objects, so a test assigning ``sys.modules[...dt].now`` never
    reached production and every undefined helper (``parse_datetime``, ``as_local``...) was a
    MagicMock that silently poisoned datetime arithmetic. This module has real, HA-faithful
    defaults: ``now()``/``utcnow()`` are wall-clock and always aware; ``as_local`` treats a
    naive value as already local and always returns an aware one (local zone = UTC here).

    ``reset()`` restores every default; tests freeze the clock through the ``frozen_now``
    fixture (tests/conftest.py), never by assigning attributes at import time.
    """
    import types  # noqa: PLC0415
    from datetime import UTC, date, datetime, timedelta  # noqa: PLC0415

    mod = types.ModuleType("homeassistant.util.dt")
    mod.UTC = UTC

    def _configured_zone() -> Any:
        """Issue #1970: Home Assistant's zone for this run (``CA_TEST_HA_TZ``); UTC when the setting is unset."""
        from tools.tz_unit_matrix import ha_time_zone  # noqa: PLC0415

        return ha_time_zone() or UTC

    mod.DEFAULT_TIME_ZONE = _configured_zone()

    def now(time_zone: Any = None) -> datetime:
        return datetime.now(time_zone or mod.DEFAULT_TIME_ZONE)

    def utcnow() -> datetime:
        return datetime.now(UTC)

    def as_local(dattim: datetime) -> datetime:
        if dattim.tzinfo is None:
            return dattim.replace(tzinfo=mod.DEFAULT_TIME_ZONE)
        return dattim.astimezone(mod.DEFAULT_TIME_ZONE)

    def as_utc(dattim: datetime) -> datetime:
        if dattim.tzinfo is None:
            dattim = dattim.replace(tzinfo=mod.DEFAULT_TIME_ZONE)
        return dattim.astimezone(UTC)

    def parse_datetime(dt_str: str | None, *, raise_on_error: bool = False) -> datetime | None:
        if not dt_str:
            return None
        try:
            return datetime.fromisoformat(dt_str)
        except ValueError, TypeError:
            if raise_on_error:
                raise
            return None

    def start_of_local_day(dt_or_d: date | datetime | None = None) -> datetime:
        if dt_or_d is None:
            dt_or_d = mod.now().date()
        elif isinstance(dt_or_d, datetime):
            dt_or_d = dt_or_d.date()
        return datetime.combine(dt_or_d, datetime.min.time(), tzinfo=mod.DEFAULT_TIME_ZONE)

    def get_time_zone(time_zone_str: str) -> Any:
        import zoneinfo  # noqa: PLC0415

        try:
            return zoneinfo.ZoneInfo(time_zone_str)
        except Exception:  # noqa: BLE001
            return None

    def get_age(date_: datetime) -> str:
        return str(mod.now() - date_ if isinstance(date_, datetime) else timedelta(0))

    defaults = {
        f.__name__: f
        for f in (now, utcnow, as_local, as_utc, parse_datetime, start_of_local_day, get_time_zone, get_age)
    }
    defaults["UTC"] = UTC
    mod._defaults = defaults

    def reset() -> None:
        """Restore every default attribute (undo freezes and any stray assignment).

        ``DEFAULT_TIME_ZONE`` is re-read from the environment each time (Issue #1970), so a test that changes the
        setting with ``monkeypatch.setenv`` gets it on the next reset, and a test that assigned its own zone loses it.
        """
        for name, value in defaults.items():
            setattr(mod, name, value)
        mod.DEFAULT_TIME_ZONE = _configured_zone()

    mod.reset = reset
    reset()
    return mod


_HA_MODULES = [
    "homeassistant",
    "homeassistant.config_entries",
    "homeassistant.const",
    "homeassistant.core",
    "homeassistant.helpers",
    "homeassistant.helpers.entity",
    "homeassistant.helpers.update_coordinator",
    "homeassistant.helpers.entity_platform",
    "homeassistant.helpers.event",
    # Issue #1102 (F6): __init__.py imports async_at_started from here.
    "homeassistant.helpers.start",
    "homeassistant.helpers.selector",
    "homeassistant.components",
    "homeassistant.components.sensor",
    "homeassistant.components.binary_sensor",
    "homeassistant.components.switch",
    "homeassistant.components.time",  # Issue #890
    "homeassistant.components.select",  # Issue #1546
    "homeassistant.components.number",  # Issue #1915
    "homeassistant.components.weather",
    "homeassistant.components.climate",
    "homeassistant.data_entry_flow",
    "homeassistant.exceptions",
    "homeassistant.util",
    # "homeassistant.util.dt" is NOT listed here: it is a real module built by _make_dt_module()
    # (Issue #1186) so ``from homeassistant.util import dt`` and ``sys.modules[...]`` agree.
    "homeassistant.components.http",
    "homeassistant.components.repairs",
    "homeassistant.components.diagnostics",
    # Issue #796: async_setup_entry()/async_unload_entry() in __init__.py do
    # `from homeassistant.components.frontend import async_register_built_in_panel`
    # (and async_remove_panel). Confirmed by direct reproduction: without this
    # module registered, that import raises ModuleNotFoundError — Python's
    # import machinery looks for "frontend" under
    # sys.modules["homeassistant.components"].__path__, which is `[]` (a mock
    # module, not a real package), and fails before ever reaching the
    # MagicMock auto-attribute fallback that makes other "from X import Y"
    # statements silently succeed elsewhere in this file. No prior test or
    # harness code exercised async_setup_entry()/async_unload_entry() (the
    # exact gap this build_headless_multi_zone() closes), so this was never
    # hit before.
    "homeassistant.components.frontend",
    "homeassistant.helpers.issue_registry",
    "homeassistant.helpers.config_validation",
    # Issue #519: entity/device registry, for the QuietCool ambient-speed sensor's
    # sibling-entity discovery (coordinator.fan_remote._speed_sensor()) — the
    # first feature in this codebase needing registry stubs.
    "homeassistant.helpers.entity_registry",
    "homeassistant.helpers.device_registry",
    "homeassistant.helpers.service",
    "aiohttp",
    "aiohttp.web",
]


# ---------------------------------------------------------------------------
# Real minimal base classes needed so HA-subclassing modules don't hit
# the metaclass conflict (MagicMock instances cannot be base classes).
# ---------------------------------------------------------------------------


class _MockHomeAssistantError(Exception):
    """Minimal stand-in for homeassistant.exceptions.HomeAssistantError.

    Issue #796 Gap 5: production's _resolve_zone_coordinator() (__init__.py)
    raises ServiceValidationError for an unknown/unloaded entry_id. Without a
    real Exception subclass here, ``from homeassistant.exceptions import
    ServiceValidationError`` would resolve to a bare MagicMock attribute —
    ``raise MagicMock(...)`` fails with "exceptions must derive from
    BaseException" before production's own validation logic ever runs, and
    ``pytest.raises(ServiceValidationError)`` in tests couldn't match it
    either. homeassistant.exceptions itself stays an auto-mocked module (see
    _HA_MODULES) — only these two names are realified, mirroring the pattern
    already used for RepairsFlow/DataUpdateCoordinator/etc. below.
    """

    def __init__(
        self,
        *args: object,
        translation_domain: str | None = None,
        translation_key: str | None = None,
        translation_placeholders: dict[str, str] | None = None,
    ) -> None:
        """Accept HA's translated-exception keywords (Issue #1341); the text is the key when no message is given."""
        super().__init__(*args)
        self.translation_domain = translation_domain
        self.translation_key = translation_key
        self.translation_placeholders = translation_placeholders

    def __str__(self) -> str:
        return super().__str__() if self.args else str(self.translation_key or "")


class _MockServiceValidationError(_MockHomeAssistantError):
    """Minimal stand-in for homeassistant.exceptions.ServiceValidationError."""


class _MockUpdateFailed(_MockHomeAssistantError):
    """Minimal stand-in for homeassistant.helpers.update_coordinator.UpdateFailed (quality scale, #1637).

    The coordinator raises it when an update fails, so it must be a real exception here, like the two above.
    """


class _MockRepairsFlow:
    """Minimal stand-in for homeassistant.components.repairs.RepairsFlow."""

    hass = None

    def async_show_form(self, *, step_id, data_schema, errors=None, description_placeholders=None):
        result = {"type": "form", "step_id": step_id, "data_schema": data_schema}
        if errors:
            result["errors"] = errors
        if description_placeholders is not None:  # Issue #1864: the notice's placeholders fill the step's text
            result["description_placeholders"] = description_placeholders
        return result

    def async_create_entry(self, *, title="", data):
        return {"type": "create_entry", "title": title, "data": data}

    def async_show_menu(self, *, step_id, menu_options, description_placeholders=None):  # Issue #1880
        return {
            "type": "menu",
            "step_id": step_id,
            "menu_options": list(menu_options),
            "description_placeholders": description_placeholders,
        }

    def async_abort(self, *, reason):  # Issue #1880
        return {"type": "abort", "reason": reason}


class _MockConfirmRepairFlow(_MockRepairsFlow):
    """Minimal stand-in for homeassistant.components.repairs.ConfirmRepairFlow."""


class _MockContext:
    """Minimal stand-in for homeassistant.core.Context (Issue #482).

    Real HA's Context carries an ``id`` (ulid), optional ``parent_id``, and
    optional ``user_id``. Every real HA ``Event`` carries a ``Context`` — this
    stub is attached to the mocked ``homeassistant.core`` module so production
    code (``automation.py``) can do ``from homeassistant.core import Context``
    and construct real, comparable id values in the test/sim environment, the
    same way it would against real HA.
    """

    def __init__(self, user_id: str | None = None, parent_id: str | None = None, id: str | None = None) -> None:  # noqa: A002
        self.id = id or uuid.uuid4().hex
        self.parent_id = parent_id
        self.user_id = user_id


class _MockDataUpdateCoordinator:
    """Minimal stand-in for homeassistant.helpers.update_coordinator.DataUpdateCoordinator."""

    def __init__(self, *args, **kwargs):
        # Real DataUpdateCoordinator.__init__(self, hass, logger, *, name, ...) — first
        # positional arg is hass. Never previously captured here (pre-#474 gap): any
        # coordinator method reading self.hass after full ClimateAdvisorCoordinator(hass,
        # config) construction would hit AttributeError. Existing tests that use this
        # pattern (test_occupancy.py, test_weather_bias.py, test_learning_toggle.py)
        # happened not to exercise a method needing self.hass before this fix.
        self.hass = args[0] if args else kwargs.get("hass")
        # Issue #1102: real HA takes config_entry from the current_entry ContextVar when
        # it is not passed (set during async_setup_entry) and then registers
        # async_shutdown with config_entry.async_on_unload — which is why HA calls
        # async_shutdown twice on every unload. Rule #8: the stub had neither, so a
        # test could not represent HA's real teardown sequence (missing, not wrong).
        self.config_entry = kwargs["config_entry"] if "config_entry" in kwargs else _current_entry.get()
        if self.config_entry is not None and hasattr(self.config_entry, "async_on_unload"):
            self.config_entry.async_on_unload(self.async_shutdown)
        self.data = None
        self.last_update_success = False
        self.update_listeners_call_count = 0
        # Issue #1102: real DataUpdateCoordinator.async_shutdown() sets this and
        # every later refresh is ignored (HA update_coordinator.py:217-222, 445).
        # The stub previously had no shutdown at all, so a test could not
        # represent HA's teardown gate — old semantics were missing, not wrong.
        self._shutdown_requested = False

    async def async_shutdown(self):
        """Real DataUpdateCoordinator.async_shutdown: stop all further refreshes."""
        self._shutdown_requested = True

    def async_update_listeners(self):
        """Real DataUpdateCoordinator method: push current ``self.data`` to subscribed entities.

        The harness has no entity subscribers, so it only counts calls (Issue #1032: the outdoor
        sensor listener now reaches ``_apply_outdoor_temp`` -> ``async_update_listeners`` for real).
        """
        self.update_listeners_call_count += 1

    async def async_request_refresh(self):
        """Stub for triggering a data refresh (ignored after async_shutdown, as in HA)."""
        if self._shutdown_requested:
            return
        await self.async_config_entry_first_refresh()

    async def async_refresh(self):
        """Real DataUpdateCoordinator.async_refresh: refresh now (ignored after async_shutdown, as in HA).

        Missing before (not wrong): production awaits it at the end of the pre-cool trigger
        (``coordinator._async_pre_cool_trigger``), so a coordinator scenario reaching pre-cool raised
        AttributeError in the harness while real HA has the method.
        """
        await self.async_request_refresh()

    async def async_config_entry_first_refresh(self):
        """Run the first data fetch (Issue #474 — coordinator-level Tier A coverage).

        Real HA's DataUpdateCoordinator calls ``_async_update_data()`` and
        raises ConfigEntryNotReady on failure; the harness only needs the
        success path since scenarios drive a synthetic, always-ready
        environment (real weather/forecast entities are seeded before this
        runs).
        """
        self.data = await self._async_update_data()
        self.last_update_success = True


class _MockCoordinatorEntity:
    """Minimal stand-in for homeassistant.helpers.update_coordinator.CoordinatorEntity."""

    def __init__(self, coordinator, *args, **kwargs):
        self.coordinator = coordinator

    @property
    def available(self) -> bool:
        """As in HA: available while the coordinator's last update succeeded (Issue #1642)."""
        return bool(getattr(self.coordinator, "last_update_success", True))

    async def async_added_to_hass(self) -> None:
        """No coordinator listener in the stub."""

    def async_on_remove(self, func) -> None:
        """Remember a teardown callback, as HA's Entity does."""
        self.__dict__.setdefault("_on_remove", []).append(func)


class _MockSensorEntity:
    """Minimal stand-in for homeassistant.components.sensor.SensorEntity."""


class _MockSwitchEntity:
    """Minimal stand-in for homeassistant.components.switch.SwitchEntity (Issue #1341: switch.py is importable)."""


class _MockTimeEntity:
    """Minimal stand-in for homeassistant.components.time.TimeEntity (Issue #890: time.py is importable)."""


class _MockSelectEntity:
    """Minimal stand-in for homeassistant.components.select.SelectEntity (Issue #1546: select.py is importable)."""


class _MockNumberEntity:
    """Minimal stand-in for homeassistant.components.number.NumberEntity (Issue #1915: number.py is importable)."""


class _NumberDeviceClass(_enum.StrEnum):
    TEMPERATURE = "temperature"


class _NumberMode(_enum.StrEnum):
    AUTO = "auto"
    BOX = "box"
    SLIDER = "slider"


class _MockRestoreSensor(_MockSensorEntity):
    """Minimal stand-in for homeassistant.components.sensor.RestoreSensor (Issue #2066)."""


class _MockBinarySensorEntity:
    """Minimal stand-in for homeassistant.components.binary_sensor.BinarySensorEntity (Issue #1749)."""


class _MockJsonResponse:
    """Minimal stand-in for the aiohttp.web.Response a real HomeAssistantView.json() returns.

    Exposes ``status`` and ``json_data`` so tests can assert on both without
    round-tripping through a real aiohttp response body.
    """

    def __init__(self, data, status_code: int = 200) -> None:
        self.status = status_code
        self.json_data = data


class _MockHomeAssistantView:
    """Minimal stand-in for homeassistant.components.http.HomeAssistantView.

    Real subclasses in api.py set ``url``/``name``/``requires_auth`` as class
    attributes and call ``self.json(data, status_code=...)`` from their
    ``get``/``post`` handlers — this provides both without pulling in aiohttp.
    """

    requires_auth = True
    cors_allowed = False

    def json(self, result, status_code: int = 200, headers=None):
        return _MockJsonResponse(result, status_code)

    def json_message(self, message, status_code: int = 200, message_code=None, headers=None):
        return _MockJsonResponse({"message": message}, status_code)


class _MockAbortFlow(Exception):
    """Minimal stand-in for homeassistant.data_entry_flow.AbortFlow.

    Real HA raises this from ``_abort_if_unique_id_configured()`` and the
    FlowManager catches it to build the abort FlowResult. Since tests here
    call step handlers directly (bypassing the FlowManager), test drivers
    must catch this themselves and convert it to an abort result — mirroring
    what the real FlowManager does, not the config flow's own dedup logic.
    """

    def __init__(self, reason: str, description_placeholders: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.description_placeholders = description_placeholders


class _MockConfigFlow:
    """Minimal stand-in for homeassistant.config_entries.ConfigFlow.

    Real ``ConfigFlow`` subclasses pass ``domain=DOMAIN`` as a class keyword
    argument (e.g. ``class ClimateAdvisorConfigFlow(ConfigFlow, domain=DOMAIN)``).
    ``object.__init_subclass__`` rejects keyword arguments, so a plain base class
    would raise ``TypeError`` at import time — this swallows them. Realifying this
    base (instead of leaving it a ``MagicMock`` attribute) is what lets the flow
    subclass become a *real* class whose methods can be exercised directly in
    tests (mirrors the SensorEntity/HomeAssistantView realification, Issue #452).
    """

    unique_id: str | None = None

    def __init_subclass__(cls, **kwargs):  # noqa: ANN001, ANN003
        # Consume HA's ``domain=`` (and any future) class kwargs.
        super().__init_subclass__()

    # Flow-result helpers — return simple sentinel dicts mirroring the shape of
    # HA's FlowResult so real step handlers can call them without aiohttp/HA.
    def async_show_form(self, **kwargs):  # noqa: ANN003
        return {"type": "form", **kwargs}

    def async_show_menu(self, **kwargs):  # noqa: ANN003
        return {"type": "menu", **kwargs}

    def async_create_entry(self, **kwargs):  # noqa: ANN003
        return {"type": "create_entry", **kwargs}

    def async_abort(self, **kwargs):  # noqa: ANN003
        return {"type": "abort", **kwargs}

    # --- unique_id / dedup helpers (Issue #808) ---------------------------
    # Minimal stand-ins for HA's ConfigFlow.async_set_unique_id() /
    # _abort_if_unique_id_configured(). Real HA looks up existing entries via
    # self._async_current_entries(), which resolves through
    # self.hass.config_entries.async_entries(self.handler). Tests configure
    # hass.config_entries.async_entries(...) to return the entries to check
    # against — the entry-matching/dedup decision itself still runs for real.
    async def async_set_unique_id(self, unique_id: str | None = None, *, raise_on_progress: bool = True):
        self.unique_id = unique_id
        return None

    def _async_current_entries(self, include_ignore: bool = True):
        entries_fn = self.hass.config_entries.async_entries
        return list(entries_fn())

    def add_suggested_values_to_schema(self, data_schema, suggested_values):  # noqa: ANN001, ANN201
        """HA's ``FlowHandler.add_suggested_values_to_schema`` (sections aside): a copy of the schema whose markers
        named in ``suggested_values`` carry them as ``suggested_value`` (Issue #1860: the setup step re-shows what was
        typed). With voluptuous mocked the schema is returned unchanged."""
        import copy  # noqa: PLC0415

        import voluptuous as vol  # noqa: PLC0415

        if not isinstance(getattr(vol, "Marker", None), type):
            return data_schema
        schema = {}
        for key, val in data_schema.schema.items():
            new_key = key
            if suggested_values and key in suggested_values and isinstance(key, vol.Marker):
                new_key = copy.copy(key)
                new_key.description = {"suggested_value": suggested_values[key.schema]}
            schema[new_key] = val
        return vol.Schema(schema)

    def _abort_if_unique_id_configured(
        self,
        updates: dict | None = None,
        reload_on_update: bool = True,
        *,
        error: str | None = None,
    ) -> None:
        if self.unique_id is None:
            return
        for entry in self._async_current_entries():
            if getattr(entry, "unique_id", None) == self.unique_id:
                raise _MockAbortFlow(error or "already_configured")


class _MockOptionsFlow:
    """Minimal stand-in for homeassistant.config_entries.OptionsFlow.

    Provides the same FlowResult helpers as :class:`_MockConfigFlow`. ``hass`` and
    ``config_entry`` are left as plain instance attributes (set by the flow
    manager in production, set directly by tests here) rather than properties, so
    tests can assign them on a partially-instantiated instance.
    """

    def async_show_form(self, **kwargs):  # noqa: ANN003
        return {"type": "form", **kwargs}

    def async_show_menu(self, **kwargs):  # noqa: ANN003
        return {"type": "menu", **kwargs}

    def async_create_entry(self, **kwargs):  # noqa: ANN003
        return {"type": "create_entry", **kwargs}

    def async_abort(self, **kwargs):  # noqa: ANN003
        return {"type": "abort", **kwargs}


REDACTED = "**REDACTED**"


class _SupportsResponse(_enum.StrEnum):
    """Real ``homeassistant.core.SupportsResponse`` values (Issue #1930: the response-only ``get_rooms`` service)."""

    NONE = "none"
    OPTIONAL = "optional"
    ONLY = "only"


def _callback(func: Any) -> Any:
    """Real ``homeassistant.core.callback``: mark the function and return it unchanged (Issue #1278).

    A MagicMock ``callback`` replaced every decorated method with one shared mock: the method
    never ran (the sealed-house WHF safety tick, the thermal sample tick and the post-grace fan
    check were all no-ops in simulation) and every call was recorded on that mock forever,
    leaking ~25 MB per generated day until the nightly runner ran out of memory.
    """
    func._hass_callback = True
    return func


def _redact_data(data, to_redact):
    """Real (non-mocked) equivalent of homeassistant.components.diagnostics.async_redact_data.

    Recursively walks dicts/lists and replaces the value of any key present in
    ``to_redact`` with the REDACTED sentinel — same behavior as HA core's helper.
    A bare MagicMock stand-in would not actually redact anything, which would make
    any test asserting redaction a no-op mirror test (see the project's "never
    mirror the logic under test" testing doctrine) — so this is a real
    implementation, not a mock.
    """
    if isinstance(data, dict):
        return {key: REDACTED if key in to_redact else _redact_data(value, to_redact) for key, value in data.items()}
    if isinstance(data, list):
        return [_redact_data(item, to_redact) for item in data]
    return data


def _register_built_in_panel(
    hass: Any,
    component_name: str,
    *,
    sidebar_title: str | None = None,
    sidebar_icon: str | None = None,
    frontend_url_path: str | None = None,
    require_admin: bool = False,
    config: dict | None = None,
    **_kwargs: Any,
) -> None:
    """Real (non-mocked) equivalent of homeassistant.components.frontend.async_register_built_in_panel.

    Tracks registered panels on ``hass.data["_panels"]`` keyed by
    ``frontend_url_path``, so harness assertions (Issue #796's
    ``teardown_cleanup`` assertion type — see multi_zone_assertions.py) can
    verify panel presence/absence across a multi-zone setup/unload sequence.
    A bare MagicMock would silently accept any call and remember nothing,
    making that assertion type unimplementable — same "real implementation,
    not a mock" reasoning as ``_redact_data`` above.
    """
    panels = hass.data.setdefault("_panels", {})
    panels[frontend_url_path] = {
        "component_name": component_name,
        "sidebar_title": sidebar_title,
        "sidebar_icon": sidebar_icon,
        "require_admin": require_admin,
        "config": config,
    }


def _remove_panel(hass: Any, frontend_url_path: str) -> None:
    """Real equivalent of homeassistant.components.frontend.async_remove_panel."""
    hass.data.get("_panels", {}).pop(frontend_url_path, None)


def _add_extra_js_url(hass: Any, url: str, es5: bool = False) -> None:
    """Real equivalent of homeassistant.components.frontend.add_extra_js_url (Issue #1930).

    Appends every call to ``hass.data["_extra_js_urls"]`` (a list, so a second registration shows as a duplicate).
    """
    hass.data.setdefault("_extra_js_urls", []).append(url)


# Issue #1102: HA's config_entries.current_entry ContextVar (set by ConfigEntry.async_setup
# around the integration's async_setup_entry). build_headless_multi_zone sets it the same way.
_current_entry: contextvars.ContextVar[Any] = contextvars.ContextVar("current_entry", default=None)


def _run_hass_job(hass: Any, job: Any, *args: Any) -> None:
    """Run a callback like HA's async_run_hass_job: a coroutine starts as an eager task."""
    result = job(*args)
    if not inspect.iscoroutine(result):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        hass.async_create_task(result)
        return
    asyncio.Task(result, loop=loop, eager_start=True)


def _async_at_started(hass: Any, at_start_cb: Any) -> Any:
    """Real-semantics homeassistant.helpers.start.async_at_started (Issue #1102, F6).

    Runs ``at_start_cb(hass)`` now if HA is already running (FakeHass.is_running), else
    once on EVENT_HOMEASSISTANT_STARTED. The returned cancel is safe after firing.
    Rule #8: the module did not exist in the stub layer (missing, not wrong).
    """
    if hass.is_running:
        _run_hass_job(hass, at_start_cb, hass)
        return lambda: None

    unsub: list[Any] = []

    def _matched(_event: Any) -> None:
        unsub.clear()
        _run_hass_job(hass, at_start_cb, hass)

    unsub.append(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _matched))

    def _cancel() -> None:
        if unsub:
            unsub.pop()()

    return _cancel


EVENT_HOMEASSISTANT_STARTED = "homeassistant_started"
EVENT_CORE_CONFIG_UPDATE = "core_config_updated"


class ConfigEntryState(_enum.StrEnum):
    """The ``homeassistant.config_entries.ConfigEntryState`` values the harness models (Issue #1639)."""

    NOT_LOADED = "not_loaded"
    SETUP_IN_PROGRESS = "setup_in_progress"
    LOADED = "loaded"
    SETUP_ERROR = "setup_error"
    UNLOAD_IN_PROGRESS = "unload_in_progress"
    FAILED_UNLOAD = "failed_unload"


class ConfigEntry:
    """Minimal stand-in for homeassistant.config_entries.ConfigEntry (Issue #796).

    Real ``ConfigEntry`` carries dozens of fields (source, unique_id, state,
    pref_disable_new_entities, ...). ``async_setup_entry()``/
    ``async_unload_entry()`` in ``__init__.py`` only ever read ``entry_id``,
    ``data``, ``title``, ``version``, and ``options`` (options is unused by
    setup/unload today but included for forward compatibility with a future
    options-flow-driven multi-zone scenario). Not subclassed anywhere in
    production, so — unlike ``_MockConfigFlow``/``_MockOptionsFlow`` above —
    this needs no ``__init_subclass__`` kwarg-swallowing; it is instantiated
    directly by harness code, never used as a base class.

    ``version`` defaults to ``config_flow.ClimateAdvisorConfigFlow.VERSION``
    (18 as of Issue #796) so a harness-built entry starts "current" and never
    accidentally trips ``async_migrate_entry()`` (a different function,
    not invoked by ``async_setup_entry()`` and not exercised by this stub).
    """

    def __init__(
        self,
        entry_id: str,
        data: dict | None = None,
        title: str = "Climate Advisor",
        version: int = 18,
        options: dict | None = None,
    ) -> None:
        self.entry_id = entry_id
        self.data = dict(data or {})
        self.title = title
        self.version = version
        self.options = dict(options or {})
        self.domain = "climate_advisor"
        self.disabled_by: str | None = None  # Issue #1986: unload asks whether the zone is being disabled
        self._on_unload: list[Any] = []
        self._update_listeners: list[Any] = []  # Issue #890
        # Issue #1639: production lists a zone only while its entry is LOADED and keeps its coordinator on
        # ``runtime_data``; the harness's setup/unload helpers (build_coordinator.py) move ``state`` and drop
        # ``runtime_data`` the way HA's ConfigEntry.async_setup/async_unload do.
        self.state = ConfigEntryState.NOT_LOADED

    def async_on_unload(self, func: Any) -> None:
        """Real ConfigEntry.async_on_unload: register a callback run when the entry unloads.

        Issue #1102. Rule #8: the stub had no on_unload list, so the second
        async_shutdown HA makes on every unload could not be represented (missing).
        """
        self._on_unload.append(func)

    def add_update_listener(self, listener: Any) -> Any:
        """Real ConfigEntry.add_update_listener: remember the listener, return its remover (Issue #890).

        The harness never saves an entry, so the listener is kept for tests that want to call it.
        """
        self._update_listeners.append(listener)
        return lambda: self._update_listeners.remove(listener)

    async def async_process_on_unload(self, hass: Any) -> None:
        """Real ConfigEntry._async_process_on_unload: run callbacks LIFO, await coroutines."""
        while self._on_unload:
            result = self._on_unload.pop()()
            if inspect.isawaitable(result):
                await result


def set_loaded_zones(hass: Any, coordinators: dict[str, Any], *, titles: dict[str, str] | None = None) -> list[Any]:
    """Make ``coordinators`` (``{entry_id: coordinator}``) the loaded zones of a MagicMock ``hass`` (Issue #1639).

    Production finds zones through ``hass.config_entries.async_loaded_entries(DOMAIN)`` and each entry's
    ``runtime_data`` (zone_registry.loaded_zones), no longer through ``hass.data[DOMAIN]``. This builds one LOADED
    stub ``ConfigEntry`` per zone (title = ``titles[entry_id]`` or the entry_id), wires ``async_loaded_entries`` to
    return them in the given order, and gives ``hass`` a real ``data`` dict when it has none (the install-wide keys,
    such as zone_registry's warning throttle, need one). ``async_entries``/``async_get_entry`` are left as the test
    set them. Returns the entries.
    """
    entries = []
    for entry_id, coordinator in coordinators.items():
        entry = ConfigEntry(entry_id=entry_id, title=(titles or {}).get(entry_id, entry_id))
        entry.runtime_data = coordinator
        entry.state = ConfigEntryState.LOADED
        entries.append(entry)
    if not isinstance(getattr(hass, "data", None), dict):
        hass.data = {}
    hass.config_entries.async_loaded_entries = lambda domain=None: list(entries)
    return entries


class _SensorStateClass(_enum.StrEnum):
    MEASUREMENT = "measurement"
    TOTAL = "total"
    TOTAL_INCREASING = "total_increasing"


class _SensorDeviceClass(_enum.StrEnum):
    DURATION = "duration"
    TEMPERATURE = "temperature"
    TEMPERATURE_DELTA = "temperature_delta"  # #1353: a room's distance outside the comfort band
    HUMIDITY = "humidity"
    PRESSURE = "pressure"
    POWER = "power"
    ENERGY = "energy"
    ENUM = "enum"  # #1637: Day Type, Trend and Occupancy Mode
    TIMESTAMP = "timestamp"


class _UnitOfTemperature(_enum.StrEnum):
    FAHRENHEIT = "°F"
    CELSIUS = "°C"
    KELVIN = "K"


class _EntityCategory(_enum.StrEnum):
    """Issue #613: first diagnostic-category entity in this codebase
    (ClimateAdvisorShadowEngineStatusSensor)."""

    CONFIG = "config"
    DIAGNOSTIC = "diagnostic"


def clear_stub_call_history() -> None:
    """Forget every call recorded on the auto-mocked ``homeassistant.*`` modules (Issue #1508).

    The stubs are module-level ``MagicMock``s that live for the whole process, and a MagicMock records
    each call with its arguments.  Production calls ``er.async_get(hass)`` on every chart-log row
    (``indoor_temp.discover_companion_sensors``, #1230 R1), so each record pinned that day's FakeHass and
    with it the day's coordinator, engine and promise journal: a 250-day nightly seed grew ~550 MB.
    ``reset_mock()`` drops only the call records; configured return values and side effects stay, and
    production never reads mock call history, so no decision or verdict can change.  Callers that run
    many sessions in one process call this before each one (``generator.run_plan`` /
    ``replay_scenario``), so at most the latest session stays reachable.
    """
    seen: set[int] = set()
    for mod_name in _HA_MODULES:
        mod = sys.modules.get(mod_name)
        if isinstance(mod, MagicMock):
            _reset_mock_tree(mod, seen)


def _reset_mock_tree(root: NonCallableMock, seen: set[int]) -> None:
    """``reset_mock()`` on ``root`` and on every mock set as an attribute anywhere below it (Issue #1874).

    A test's ``patch("custom_components.climate_advisor.ir.async_delete_issue")`` puts the original child back with
    setattr when it exits, and from then on the parent's own ``reset_mock()`` no longer reaches it. Production imports
    ``issue_registry`` as a child of the ``homeassistant.helpers`` stub, so such a child sits two levels down. Its
    calls, each holding that day's FakeHass, then piled up for the rest of the process, but only in runs where a test
    like that came first: the unit badge's two order-dependent failures in ``test_ha_stub_callback_1278.py``.
    """
    stack: list[NonCallableMock] = [root]
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        node.reset_mock()
        stack.extend(v for v in vars(node).values() if isinstance(v, NonCallableMock))
        stack.extend(v for v in node._mock_children.values() if isinstance(v, NonCallableMock))


def install_ha_stubs() -> None:
    """Install homeassistant.* mock modules into sys.modules (idempotent).

    Safe to call multiple times — each module is only injected once.
    Also ensures the project root is on sys.path so
    ``custom_components.climate_advisor`` resolves.
    """
    # Ensure project root on path so custom_components imports work.
    # The project root is two directories above this file:
    #   tools/sim_harness/ha_stubs.py → tools/ → <project root>
    _project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _project_root not in sys.path:
        sys.path.insert(0, _project_root)

    # Inject all HA mock modules (idempotent guard)
    for mod_name in _HA_MODULES:
        if mod_name not in sys.modules:
            sys.modules[mod_name] = _make_mock_module(mod_name)

    # Issue #1186: one real dt module; the parent's ``.dt`` attribute and sys.modules entry must
    # be the SAME object (production binds the attribute, tests used to assign the entry).
    if "homeassistant.util.dt" not in sys.modules:
        sys.modules["homeassistant.util.dt"] = _make_dt_module()
    sys.modules["homeassistant.util"].dt = sys.modules["homeassistant.util.dt"]
    sys.modules["homeassistant"].util = sys.modules["homeassistant.util"]

    # Attach real base classes to the already-installed mock modules.
    # These assignments are idempotent — re-assigning the same class is harmless.
    repairs = sys.modules["homeassistant.components.repairs"]
    repairs.RepairsFlow = _MockRepairsFlow
    repairs.ConfirmRepairFlow = _MockConfirmRepairFlow

    duc = sys.modules["homeassistant.helpers.update_coordinator"]
    duc.DataUpdateCoordinator = _MockDataUpdateCoordinator
    duc.CoordinatorEntity = _MockCoordinatorEntity
    duc.UpdateFailed = _MockUpdateFailed

    # Issue #519: `from homeassistant.helpers import entity_registry as er` resolves via
    # the PARENT mock's attribute, not sys.modules[...] directly, when the parent
    # (homeassistant.helpers) is itself a MagicMock — an auto-mocked attribute access
    # returns a NEW, unrelated MagicMock, not the real registered submodule. Same failure
    # mode already documented below for `homeassistant.config_entries`; same fix: pin the
    # parent's attribute to the actual registered submodule object.
    helpers = sys.modules["homeassistant.helpers"]
    helpers.entity_registry = sys.modules["homeassistant.helpers.entity_registry"]
    helpers.device_registry = sys.modules["homeassistant.helpers.device_registry"]
    helpers.entity = sys.modules["homeassistant.helpers.entity"]

    entity_mod = sys.modules["homeassistant.helpers.entity"]
    entity_mod.EntityCategory = _EntityCategory

    core = sys.modules["homeassistant.core"]
    core.Context = _MockContext
    core.callback = _callback
    core.SupportsResponse = _SupportsResponse  # Issue #1930: climate_advisor.get_rooms answers

    exceptions_mod = sys.modules["homeassistant.exceptions"]
    exceptions_mod.HomeAssistantError = _MockHomeAssistantError
    exceptions_mod.ServiceValidationError = _MockServiceValidationError

    sensor = sys.modules["homeassistant.components.sensor"]
    sensor.SensorEntity = _MockSensorEntity
    sensor.RestoreSensor = _MockRestoreSensor
    sys.modules["homeassistant.components.switch"].SwitchEntity = _MockSwitchEntity
    sys.modules["homeassistant.components.binary_sensor"].BinarySensorEntity = _MockBinarySensorEntity
    sys.modules["homeassistant.components.time"].TimeEntity = _MockTimeEntity  # Issue #890
    sys.modules["homeassistant.components.select"].SelectEntity = _MockSelectEntity  # Issue #1546
    _number = sys.modules["homeassistant.components.number"]  # Issue #1915
    _number.NumberEntity = _MockNumberEntity
    _number.NumberDeviceClass = _NumberDeviceClass
    _number.NumberMode = _NumberMode
    sensor.SensorStateClass = _SensorStateClass
    sensor.SensorDeviceClass = _SensorDeviceClass

    http = sys.modules["homeassistant.components.http"]
    http.HomeAssistantView = _MockHomeAssistantView

    diagnostics = sys.modules["homeassistant.components.diagnostics"]
    diagnostics.async_redact_data = _redact_data
    diagnostics.REDACTED = REDACTED

    # Issue #796: real (not MagicMock) panel-tracking functions — see
    # _register_built_in_panel/_remove_panel docstrings for why a MagicMock
    # is insufficient here (the teardown_cleanup assertion type needs to
    # observe actual panel presence/absence).
    frontend = sys.modules["homeassistant.components.frontend"]
    frontend.async_register_built_in_panel = _register_built_in_panel
    frontend.async_remove_panel = _remove_panel
    frontend.add_extra_js_url = _add_extra_js_url

    # Realify the flow base classes so config_flow.py's ConfigFlow/OptionsFlow
    # subclasses become *real* classes (a MagicMock base makes the subclass a
    # MagicMock, forcing mirror-logic tests). See _MockConfigFlow docstring.
    config_entries = sys.modules["homeassistant.config_entries"]
    config_entries.ConfigFlow = _MockConfigFlow
    config_entries.OptionsFlow = _MockOptionsFlow
    # config_entries.ConfigEntry (Issue #796) — only ever used as a type
    # annotation in production (`from __future__ import annotations` makes
    # it a string, never evaluated at runtime), so this is attached for
    # parity/forward-compatibility rather than because anything currently
    # evaluates it at import time.
    config_entries.ConfigEntry = ConfigEntry
    config_entries.ConfigEntryState = ConfigEntryState
    config_entries.current_entry = _current_entry

    # Issue #1102 (F6): real-semantics async_at_started, and the STARTED event name it
    # listens for (a real string so tests can fire it on FakeHass's bus).
    sys.modules["homeassistant.helpers.start"].async_at_started = _async_at_started
    helpers.start = sys.modules["homeassistant.helpers.start"]

    def _async_register_admin_service(hass, domain, service, service_func, schema=None, **kwargs):
        hass.services.async_register(domain, service, service_func, schema=schema, **kwargs)

    sys.modules["homeassistant.helpers.service"].async_register_admin_service = _async_register_admin_service
    helpers.service = sys.modules["homeassistant.helpers.service"]
    sys.modules["homeassistant.const"].EVENT_HOMEASSISTANT_STARTED = EVENT_HOMEASSISTANT_STARTED
    sys.modules["homeassistant.const"].EVENT_CORE_CONFIG_UPDATE = EVENT_CORE_CONFIG_UPDATE

    # Issue #808: real AbortFlow exception so _abort_if_unique_id_configured()
    # can raise it and test drivers can catch it, mirroring the real
    # FlowManager's step-exception handling.
    sys.modules["homeassistant.data_entry_flow"].AbortFlow = _MockAbortFlow
    # config_flow.py uses ``from homeassistant import config_entries`` (parent +
    # attribute), which otherwise binds an auto-generated child MagicMock instead
    # of the patched submodule above. Pin the parent attribute to the real
    # sys.modules entry so the realified bases are actually seen.
    sys.modules["homeassistant"].config_entries = config_entries

    const = sys.modules["homeassistant.const"]
    const.UnitOfTemperature = _UnitOfTemperature

    # voluptuous — use real package if available, mock otherwise
    if "voluptuous" not in sys.modules:
        try:
            import voluptuous as _vol_check  # noqa: F401
            import voluptuous.error  # noqa: F401
        except ImportError:
            sys.modules["voluptuous"] = _make_mock_module("voluptuous")
            sys.modules["voluptuous.error"] = _make_mock_module("voluptuous.error")

    # Issue #1341: the one headless entry point for the translation catalogs. Production reads them once in
    # ``async_setup_entry``; the harness, simulate.py and every tool that renders (all of them call this function)
    # never run setup, so read them here, once. ``ensure_catalogs`` never raises and is a no-op afterwards.
    from custom_components.climate_advisor import i18n as _i18n  # noqa: PLC0415 - needs the stubs installed first

    _i18n.ensure_catalogs()
