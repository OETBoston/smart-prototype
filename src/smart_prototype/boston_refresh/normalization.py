"""Audited, conservative conversion of existing evidence; no model calls."""

import json
import re
from copy import deepcopy

VERSION = "20261021-v1"
PERIODS = {"snow emergency", "holidays", "game days", "school days"}
PURPOSES = {"emergency_use", "pickup_dropoff"}
DESCRIPTORS = {"street cleaning", "bike lane", "driveway"}


def words(value: str) -> str:
    return " ".join(value.lower().replace("_", " ").split()).strip(" .:")


def period(value: object) -> list[str] | None:
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not values:
        return None
    normalized = []
    for item in values:
        if not isinstance(item, str):
            return None
        item = re.sub(r"^(during|on) (?:a |the )?", "", words(item))
        # Do not turn exclusions or event-relative hours into positive periods.
        if item not in PERIODS:
            return None
        normalized.append(item)
    return sorted(set(normalized))


def normalize_fields(
    fields: list[dict], transcription: str
) -> tuple[list[dict], list[dict]]:
    output = deepcopy(fields)
    by_name = {field["name"]: field for field in output}
    audit = []

    def change(
        field: dict,
        value: object,
        reason: str,
        status: str = "readable",
        text: str | None = None,
    ) -> None:
        before = deepcopy(field)
        field.update(value_json=json.dumps(value), status=status)
        if text is not None:
            field["visible_text"] = text
        if field != before:
            audit.append(
                {
                    "version": VERSION,
                    "field": field["name"],
                    "reason": reason,
                    "before": before,
                    "after": deepcopy(field),
                }
            )

    def descriptor(field: dict) -> bool:
        value = json.loads(field["value_json"])
        return (
            isinstance(value, str)
            and words(value) in DESCRIPTORS
            and words(value) in words(transcription)
            and words(field.get("visible_text", "")) == words(value)
        )

    designated = by_name.get("designated_period")
    if designated and designated["status"] == "readable":
        normalized = period(json.loads(designated["value_json"]))
        if normalized and period(designated.get("visible_text", "")) == normalized:
            change(designated, normalized, "supported_period_list")
        elif descriptor(designated):
            change(
                designated,
                None,
                "sign_description_is_not_a_calendar_condition",
                "not_applicable",
            )

    purpose = by_name.get("purposes")
    if purpose and purpose["status"] == "readable":
        value = json.loads(purpose["value_json"])
        if isinstance(value, str) and value in PURPOSES:
            change(purpose, [value], "supported_purpose_list")

    calendar = by_name.get("calendar_other")
    if calendar and calendar["status"] == "readable":
        normalized = period(json.loads(calendar["value_json"]))
        existing = json.loads(designated["value_json"]) if designated else None
        if (
            normalized
            and period(calendar.get("visible_text", "")) == normalized
            and designated
            and (existing is None or period(existing) == normalized)
        ):
            change(
                designated,
                normalized,
                "supported_period_from_calendar_evidence",
                text=calendar["visible_text"],
            )
            change(
                calendar,
                None,
                "condition_preserved_in_designated_period",
                "not_applicable",
            )
        elif descriptor(calendar):
            change(
                calendar,
                None,
                "sign_description_is_not_a_calendar_condition",
                "not_applicable",
            )
    return output, audit
