"""Coercion helpers shared by the record→review→run IR modules
(assembly_ir / batch_ir / macro_ir).

These were byte-identical private copies in each lane; hoisted here so a
message or bounds tweak cannot drift between lanes. Names and error
messages are unchanged from the copies they replace. Like the lanes
themselves this module is deliberately solidworks-free — never grow a
solidworks (or any heavier) import here.
"""

from __future__ import annotations

from typing import Any


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _coerce_confidence(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 10:
        raise ValueError(f"{field_name} must be an integer 0-10 or None")
    return value


def _coerce_str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{field_name} must be a list of strings or None")
    return [v.strip() for v in value]
