"""Database serialization of policy associations and source UUID arrays."""

from copy import deepcopy
from uuid import UUID

import pytest

from smart_prototype.boston_refresh import database
from smart_prototype.boston_refresh.review import api_rows, publication_key


def test_equivalent_policies_are_linked_once_per_zone() -> None:
    rule = {
        "priority": 3,
        "rules": [{"activity": "no parking", "user_classes": ["taxi", "bus"]}],
    }
    equivalent = {
        "priority": 3,
        "rules": [{"user_classes": ["bus", "taxi"], "activity": "no parking"}],
    }
    timed = {**rule, "time_spans": [{"days_of_week": ["mon"]}]}
    stronger = {**rule, "priority": 2}
    line = {"type": "LineString", "coordinates": [[-71.06, 42.35], [-71.061, 42.351]]}
    segments = [
        {
            "segment_id": "first",
            "geography": line,
            "policy_list": [rule, deepcopy(rule), equivalent, timed, stronger],
        },
        {"segment_id": "second", "geography": line, "policy_list": [rule, equivalent]},
    ]
    original = deepcopy(segments)
    result = api_rows(segments, "2026-10-21T00:00:00+00:00")
    pairs = [
        (r["curb_zone_id"], r["curb_policy_id"]) for r in result["curb_zone_policies"]
    ]
    assert len(pairs) == len(set(pairs)) == 4
    assert sum(zone == "first" for zone, _ in pairs) == 3
    assert sum(zone == "second" for zone, _ in pairs) == 1
    assert len(result["curb_policies"]) == 3
    assert segments == original


def test_uuid_arrays_preserve_null_empty_and_validated_ids(monkeypatch) -> None:
    captured = []
    monkeypatch.setattr(database, "columns", lambda *args: {"anchors": "_uuid"})
    monkeypatch.setattr(database.sql.Composed, "as_string", lambda *args: "insert")
    monkeypatch.setattr(
        database, "execute_values", lambda cur, query, rows, **kw: captured.extend(rows)
    )
    identity = "60623901-c6c9-5d2c-8478-b8d59ed11e8b"
    database.insert_rows(
        None,
        "s",
        "t",
        [{"anchors": None}, {"anchors": []}, {"anchors": [identity, UUID(identity)]}],
    )
    assert captured == [(None,), ("{}",), ("{" + identity + "," + identity + "}",)]
    with pytest.raises(ValueError):
        database.insert_rows(None, "s", "t", [{"anchors": ["bad-id"]}])


def test_meter_names_distinguish_otherwise_identical_policies() -> None:
    first = {
        "name": "Meter zone A",
        "priority": 3,
        "rules": [{"activity": "parking", "rate": {"rate": 200, "rate_unit": "hour"}}],
    }
    second = {**first, "name": "Meter zone B"}
    assert publication_key(first) != publication_key(second)
    assert publication_key(first) == publication_key({**first, "description": "Edited"})
