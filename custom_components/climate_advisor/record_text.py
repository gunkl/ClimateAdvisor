"""English rendering of a ``Msg`` for stored records and the AI input (Issue #1341, D4).

Records (the event log ``reason``/``detail``, ``last_action_reason``, the activity record text fed to the AI
investigator) keep English bytes; display languages re-render the sibling ``*_key``/``*_params``. Production loads
the catalogs once in ``async_setup``, before any zone (Issue #1673). Headless callers (the simulation harness,
unit tests, tools) never run setup; they call ``i18n.ensure_catalogs()`` once at their entry point (never raises,
never loads twice).
"""

from __future__ import annotations

from typing import Any, overload

from . import i18n


def record_en(value: Any) -> Any:
    """English text of a ``Msg``; anything else (a legacy plain ``str``, ``None``) passes through unchanged."""
    if isinstance(value, i18n.Msg):
        return i18n.render_en(value)
    return value


class MsgText(str):
    """The English text of a ``Msg`` that still carries the message (``.msg``).

    A reason/detail written as ``MsgText`` behaves as the exact English ``str`` everywhere (comparison, ``in``,
    ``startswith``, JSON, f-strings, test assertions) while the event log can also store ``<field>_key`` /
    ``<field>_params`` for display in another language (``coordinator._emit_event`` reads ``.msg``). Joining it
    with another string (``+``, an f-string) yields a plain ``str``; a composite sentence must be one ``Msg``.
    """

    msg: i18n.Msg

    def __new__(cls, msg: i18n.Msg) -> MsgText:
        obj = super().__new__(cls, record_en(msg))
        obj.msg = msg
        return obj


@overload
def msg_text(value: i18n.Msg) -> MsgText: ...
@overload
def msg_text[T](value: T) -> T: ...
def msg_text(value: Any) -> Any:
    """``Msg`` -> ``MsgText`` (English text plus the message); ``str``/``MsgText``/``None`` pass through unchanged."""
    return MsgText(value) if isinstance(value, i18n.Msg) else value


msg_of = i18n.msg_of  # one reader for every carrier (Msg, MsgText, CodedText, CardText); re-exported here
code_of = i18n.code_of


def split_msg_fields(data: dict) -> dict:
    """Issue #1341 (D4): a ``Msg`` (or ``MsgText``) in an event field (``reason``, ``detail``, ``fan_mode_change``,
    ...) is stored as its English text (the record field is unchanged, so the harness and the AI investigator read
    the same bytes) plus ``<field>_key`` and ``<field>_params`` (``Msg.to_wire``) for the dashboard to re-render in
    the viewer's language. A plain ``str`` (legacy call sites) is left exactly as given, with no key fields.
    """
    if not any(msg_of(v) is not None for v in data.values()):
        return data
    out = dict(data)
    for field_name, value in data.items():
        msg = msg_of(value)
        if msg is not None:
            wire = msg.to_wire()
            out[field_name] = record_en(msg)
            out[f"{field_name}_key"] = wire["key"]
            out[f"{field_name}_params"] = wire["params"]
    return out


def _R(key: str, **params: Any) -> MsgText:
    """A catalog message of the ``activity`` area as a record ``reason`` (English text plus the message, #1341)."""
    return MsgText(i18n.Msg(f"activity.{key}", **params))


def _yn_flag(flag: Any) -> str:
    """``select`` argument for an optional clause."""
    return "yes" if flag else "no"


def _nest(value: Any) -> Any:
    """A reason as a message parameter: its ``Msg`` when it carries one, else the plain text."""
    return msg_of(value) or str(value)
