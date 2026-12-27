"""The telemetry CSV text for one session, checked against the published Sample model."""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from ota_sim.api import contract_models as contract
from ota_sim.api import technician_views as views

SAMPLE_COLUMNS = tuple(contract.Sample.model_fields)

_TEXT_LEADS = frozenset("=+-@|%")
_WIDE_TEXT_LEADS = frozenset("\uff1d\uff0b\uff0d\uff20")


def _is_white_space(character: str) -> bool:
    return character.isspace() or character == "\ufeff"


def csv_text_cell(value: str) -> str:
    """Neutralise one text cell for a spreadsheet program.

    Control characters other than tab and line breaks become U+FFFD. A cell whose
    first non-white character can begin a formula (also its wide form), or whose
    first character is a tab or a line break, gets a leading apostrophe.
    """

    cleaned = "".join(
        character
        if character in "\t\n\r" or not (ord(character) < 0x20 or 0x7F <= ord(character) <= 0x9F)
        else "\ufffd"
        for character in value
    )
    if not cleaned:
        return cleaned
    first = next((character for character in cleaned if not _is_white_space(character)), "")
    starts_formula = first in _TEXT_LEADS or first in _WIDE_TEXT_LEADS
    if cleaned[0] in "\t\n\r" or starts_formula:
        return "'" + cleaned
    return cleaned


def _csv_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return csv_text_cell(value)
    return str(value)


def render_telemetry_csv(
    *,
    session_id: UUID,
    synthetic_code: str,
    policy_version: str,
    policy_hash: str,
    rows: Sequence[Mapping[str, Any]],
) -> str:
    """The telemetry export as UTF-8 CSV text, one row per delivered report."""

    samples = [views.sample_from_row(row) for row in rows]
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\r\n")
    fields = list(SAMPLE_COLUMNS)
    writer.writerow(
        ["data_label", "session_id", "synthetic_code", "policy_version", "policy_hash", *fields]
    )
    for sample in samples:
        values = sample.model_dump(mode="json")
        writer.writerow(
            [
                _csv_value("SYNTHETIC"),
                _csv_value(str(session_id)),
                _csv_value(synthetic_code),
                _csv_value(policy_version),
                _csv_value(policy_hash),
                *[_csv_value(values[name]) for name in fields],
            ]
        )
    return output.getvalue()
