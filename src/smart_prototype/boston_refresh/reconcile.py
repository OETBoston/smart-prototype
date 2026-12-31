"""Source-neutral evidence reconciliation and conservative policy compilation."""

from __future__ import annotations

import json
from collections import defaultdict
from copy import deepcopy
from itertools import combinations
from uuid import NAMESPACE_URL, uuid5

from curb_utils.policy_composition import (
    UnsupportedSchedule,
    _possibly_overlaps,
    _relation,
    policy_fingerprint,
    subtract_time_spans,
)
from sign_reader.evidence import ObservedField
from sign_reader.models import Policy
from sign_reader.priority_engine import get_policy_priority

from .normalization import normalize_fields

REQUIRED = {
    "activity",
    "days_of_week",
    "time_of_day_start",
    "time_of_day_end",
    "arrow",
    "months",
    "weeks_of_month",
    "designated_period",
    "calendar_other",
    "max_stay",
    "max_stay_unit",
    "user_classes",
    "user_classes_except",
    "purposes",
}
ABSENT_DEFAULTS = {
    "days_of_week": ["sun", "mon", "tue", "wed", "thu", "fri", "sat"],
    "time_of_day_start": "00:00",
    "time_of_day_end": "00:00",
    "arrow": "none",
}
RULE_KEYS = {
    "activity",
    "max_stay",
    "max_stay_unit",
    "user_classes",
    "user_classes_except",
    "purposes",
}
TIME_KEYS = {
    "days_of_week",
    "time_of_day_start",
    "time_of_day_end",
    "months",
    "weeks_of_month",
    "designated_period",
}


def merge_fields(observations: list[dict]) -> tuple[dict, list[dict]]:
    """Only call for observations already assigned to one physical sign/regulation.

    A human-verified value wins over directly legible photo evidence. Automated
    readers cannot manufacture human verification or break credible ties by date.
    """
    grouped, audit = defaultdict(list), []
    for observation in observations:
        for raw in observation["fields"]:
            field = ObservedField.model_validate(raw)
            usable = field.status == "readable" or (
                field.status in {"not_printed", "not_applicable"}
                and observation.get("whole_face_visible", False)
            )
            if usable:
                grouped[field.name].append((observation, field))
    merged = {}
    for name, choices in grouped.items():
        rank = max(3 if row.get("human_verified") else 2 for row, _ in choices)
        best = [
            (row, field)
            for row, field in choices
            if (3 if row.get("human_verified") else 2) == rank
        ]
        values = defaultdict(list)
        for row, field in best:
            value = json.loads(field.value_json)
            if field.status in {"not_printed", "not_applicable"}:
                value = ABSENT_DEFAULTS.get(name)
            if isinstance(value, list) and name in {
                "days_of_week",
                "months",
                "weeks_of_month",
                "user_classes",
                "user_classes_except",
                "purposes",
            }:
                value = sorted(set(value), key=str)
                if not value and name in {
                    "user_classes",
                    "user_classes_except",
                    "purposes",
                }:
                    value = None
            values[json.dumps(value, sort_keys=True)].append(row["evidence_id"])
        refs = sorted({row["evidence_id"] for row, _ in best})
        if len(values) > 1:
            audit.append(
                {
                    "action": "unresolved",
                    "field": name,
                    "values": dict(values),
                    "sources": refs,
                }
            )
        else:
            value = json.loads(next(iter(values)))
            merged[name] = {"value": value, "sources": refs, "reliability": rank}
            audit.append(
                {
                    "action": "selected",
                    "field": name,
                    **merged[name],
                    "other_evidence": sorted(
                        {row["evidence_id"] for row, _ in choices} - set(refs)
                    ),
                }
            )
    return merged, audit


def compile_policy(merged: dict) -> tuple[dict | None, list[str]]:
    missing = sorted(REQUIRED - set(merged))
    if missing:
        return None, [f"unknown:{key}" for key in missing]
    values = {key: field["value"] for key, field in merged.items()}
    if values.get("calendar_other"):
        return None, ["unsupported_calendar"]
    if values["arrow"] not in {"left", "right", "both", "none"}:
        return None, ["unknown_arrow"]
    if (values["max_stay"] is None) != (values["max_stay_unit"] is None):
        return None, ["incomplete_duration"]
    if values["max_stay"] is not None and (
        not isinstance(values["max_stay"], int) or values["max_stay"] <= 0
    ):
        return None, ["invalid_duration"]
    # An empty weekday list is not a proven schedule.
    if not values["days_of_week"]:
        return None, ["empty_schedule"]
    rule = {key: values[key] for key in RULE_KEYS if values[key] is not None}
    span = {key: values[key] for key in TIME_KEYS if values[key] is not None}
    try:
        policy = Policy.model_validate({"rules": [rule], "time_spans": [span]})
        policy.priority = get_policy_priority(policy)
    except (ValueError, TypeError):
        return None, ["unsupported_policy"]
    return json.loads(policy.model_dump_json()), []


def reconcile_readings(
    readings: list[dict], matches: dict | None = None
) -> tuple[list[dict], list[dict]]:
    """Use source identity or documented matches; never proximity-based fusion."""
    groups, audit = defaultdict(list), []
    matches = matches or {}
    for record in readings:
        if not record.get("reading"):
            continue
        faces = record["reading"]["result"]["signs"]
        mains = [face for face in faces if face["role"] == "main"]
        for face in faces:
            identity = (
                f"{record['observation_id']}:{record['sha256']}:{face['face_label']}"
            )
            if face["role"] != "main":
                audit.append(
                    {
                        "evidence_id": identity,
                        "reason": "ancillary_or_supplemental",
                        "face": face,
                    }
                )
                continue
            if face["source_location"] != "same_pole":
                audit.append(
                    {
                        "evidence_id": identity,
                        "reason": "unresolved_location",
                        "face": face,
                    }
                )
                continue
            match = matches.get(identity)
            if match and (not match.get("reason") or not match.get("physical_sign_id")):
                raise ValueError(
                    "Explicit sign matches require physical_sign_id and reason"
                )
            if match:
                physical = str(match["physical_sign_id"])
            elif len(mains) == 1:
                physical = record["observation_id"]
            else:
                # Different images of a multi-face pole require a reviewed match;
                # identical image bytes still share a deterministic face identity.
                physical = identity
            regulations = face["regulations"]
            for index, regulation in enumerate(regulations):
                normalized_fields, normalization = normalize_fields(
                    regulation["fields"], face.get("transcription", "")
                )
                # Multiple schedules cannot be paired by model list order across photos.
                key = (
                    physical
                    if len(regulations) == 1
                    else f"{identity}:regulation:{index}"
                )
                groups[key].append(
                    {
                        "evidence_id": f"{identity}:{index}",
                        "physical_sign_id": physical,
                        "observation_id": record["observation_id"],
                        "source": record["source"],
                        "whole_face_visible": face["whole_face_visible"],
                        "fields": normalized_fields,
                        "normalization_audit": normalization,
                        "transcription": face["transcription"],
                    }
                )
    candidates = []
    for key, observations in sorted(groups.items()):
        fields, decisions = merge_fields(observations)
        policy, exceptions = compile_policy(fields)
        sources = sorted({o["observation_id"] for o in observations})
        candidate = {
            "candidate_id": str(uuid5(NAMESPACE_URL, f"boston-sign-policy:{key}")),
            "physical_sign_id": observations[0]["physical_sign_id"],
            "observation_ids": sources,
            "evidence_ids": sorted(o["evidence_id"] for o in observations),
            "fields": fields,
            "policy": policy,
            "arrow": fields.get("arrow", {}).get("value"),
            "status": "ready" if policy else "partial",
            "exceptions": exceptions,
            "field_audit": decisions,
            "normalization_audit": [
                {"evidence_id": o["evidence_id"], **entry}
                for o in observations
                for entry in o["normalization_audit"]
            ],
            "reliability": min(
                (value["reliability"] for value in fields.values()), default=0
            ),
            "completeness": len(fields),
        }
        candidates.append(candidate)
    return candidates, audit


def compose_interval(
    policies: list[dict], candidates: dict
) -> tuple[list[dict], list[dict]]:
    """Resolve only supported conflicts in this spatial interval, retaining times.

    Physical/default/meter policies have no candidate ID and are protected. All
    comparisons use original schedules so iteration order cannot choose a winner.
    """
    atoms = []
    for policy in policies:
        if policy.get("policy_id") not in candidates:
            atoms.append(
                {
                    "policy": deepcopy(policy),
                    "candidate": None,
                    "subtract": [],
                    "omit": False,
                }
            )
        else:
            for rule in policy["rules"]:
                atoms.append(
                    {
                        "policy": {**deepcopy(policy), "rules": [rule]},
                        "candidate": candidates[policy["policy_id"]],
                        "subtract": [],
                        "omit": False,
                    }
                )
    audit = []
    for left, right in combinations(atoms, 2):
        if left["candidate"] is None or right["candidate"] is None:
            continue
        lp, rp = left["policy"], right["policy"]
        relation = _relation(lp["rules"][0], rp["rules"][0])
        if relation == "compatible" or not _possibly_overlaps(
            lp.get("time_spans"), rp.get("time_spans")
        ):
            continue
        lq = (left["candidate"]["reliability"], left["candidate"]["completeness"])
        rq = (right["candidate"]["reliability"], right["candidate"]["completeness"])
        entry = {"left": lp["policy_id"], "right": rp["policy_id"], "reason": relation}
        try:
            # Verify subtraction is supported in both directions before choosing.
            subtract_time_spans(lp.get("time_spans"), rp.get("time_spans"))
            subtract_time_spans(rp.get("time_spans"), lp.get("time_spans"))
            if relation == "conflict" and lq != rq:
                loser, winner = (left, right) if lq < rq else (right, left)
                loser["subtract"].append(winner["policy"].get("time_spans"))
                entry.update(
                    action="superseded_overlap", winner=winner["policy"]["policy_id"]
                )
            elif relation == "conflict":
                left["subtract"].append(rp.get("time_spans"))
                right["subtract"].append(lp.get("time_spans"))
                entry.update(action="unresolved", reason="equally_reliable_conflict")
            else:
                left["omit"] = right["omit"] = True
                entry.update(action="unresolved")
        except UnsupportedSchedule:
            left["omit"] = right["omit"] = True
            entry.update(action="unresolved", reason="unsupported_calendar_difference")
        audit.append(entry)
    output, refs = {}, defaultdict(set)
    for atom in atoms:
        if atom["omit"]:
            continue
        policy = atom["policy"]
        spans = policy.get("time_spans")
        for removal in atom["subtract"]:
            spans, _ = subtract_time_spans(spans, removal)
            if spans == []:
                break
        if spans == []:
            continue
        if atom["subtract"]:
            policy["time_spans"] = spans
        source_id = policy.pop("policy_id", None)
        fingerprint = policy_fingerprint(policy)
        output[fingerprint] = policy
        if source_id:
            refs[fingerprint].add(source_id)
    audit.extend(
        {
            "action": "retained",
            "policy_fingerprint": key,
            "source_candidates": sorted(refs[key]),
        }
        for key in sorted(output)
    )
    return [output[key] for key in sorted(output)], audit
