import json
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from typing import Any, Dict, NamedTuple

import pandas as pd
from curb_utils.logging import get_logger

from .collision import keys_collide, policy_key
from .policy_defaults import BUS_STOP_POLICY, FIRE_HYDRANT_POLICY

logger = get_logger(__name__)


# Configuration
class Direction(StrEnum):
    TOWARD = "TOWARD"
    AWAY = "AWAY"


class Event(NamedTuple):
    """One row of the event log: a segment, or an arrow of a policy."""

    type: str
    id: Any
    policy: Any = None
    direction: Any = None
    source: Any = None
    fixed_extent: bool = False
    explicit: bool = True
    # Precomputed `policy_key(policy)`; computed on demand when None
    key: str | None = None


EVENT_COLUMNS = [
    "type",
    "id",
    "policy",
    "direction",
    "source",
    "fixed_extent",
    "explicit",
]


class LocationPolicy(NamedTuple):
    """A policy read at an asset location (see `build_location_index`)."""

    policy: Any
    key: str
    arrow: Any
    source: Any
    fixed_extent: bool


@dataclass
class _ActivePolicy:
    policy: Any
    source: Any
    fixed_extent: bool = False
    # False when the sign had no arrow, so its direction was inferred
    explicit: bool = True
    # Identifies one opening of the policy within a pass
    run: int = 0


@lru_cache(maxsize=None)
def _parse_json(policy: str) -> object:
    return json.loads(policy)


def _parse_policy(policy: object) -> object:
    return _parse_json(policy) if isinstance(policy, str) else policy


def _policy_and_key(event: Event) -> tuple[object, str]:
    policy = _parse_policy(event.policy)
    return policy, event.key if event.key is not None else policy_key(policy)


def _is_missing(value: object) -> bool:
    return value is None or (isinstance(value, float) and value != value)


def build_location_index(
    df_location_policies: pd.DataFrame,
) -> Dict[Any, list[LocationPolicy]]:
    """Policies per asset location, in table order, with their keys computed once.

    Rows without a policy are skipped, as in the event log.
    """
    index: Dict[Any, list[LocationPolicy]] = defaultdict(list)
    cols = df_location_policies.columns
    sources = (
        df_location_policies["source_id"]
        if "source_id" in cols
        else [None] * len(df_location_policies)
    )
    fixed = (
        df_location_policies["fixed_extent"]
        if "fixed_extent" in cols
        else [False] * len(df_location_policies)
    )
    keys: Dict[int, str] = {}
    for loc, policy, arrow, source, is_fixed in zip(
        df_location_policies["asset_location_id"],
        df_location_policies["policy_json"],
        df_location_policies["policy_arrow"],
        sources,
        fixed,
        strict=True,
    ):
        if _is_missing(policy):
            continue
        parsed = _parse_policy(policy)
        key = keys.get(id(parsed))
        if key is None:
            key = keys[id(parsed)] = policy_key(parsed)
        index[loc].append(LocationPolicy(parsed, key, arrow, source, bool(is_fixed)))
    return dict(index)


def policy_priority(policy: object) -> float:
    """CDS priority; lower is stricter. Missing priorities sort last."""
    p = policy.get("priority") if isinstance(policy, dict) else None
    return float("inf") if p is None else p


def are_companions(
    key_a: str, source_a: object, key_b: str, source_b: object, bundles: Dict
) -> bool:
    """Policies read from one sign (or restated by it) are meant to coexist."""
    return key_b in bundles.get(source_a, ()) or key_a in bundles.get(source_b, ())


def collide(key_a: str, key_b: str) -> bool:
    return keys_collide(*sorted((key_a, key_b)))


def _resolve_same_pole(
    active_policies: Dict[str, _ActivePolicy],
    opened: set[str],
    bundles: Dict[Any, set[str]],
) -> list[tuple[str, str]]:
    """Among colliding policies opened (or restated) at one pole, keep the stricter.

    Strength is the CDS priority (lower wins), then an explicit arrow over an
    inferred one, then the policy key for determinism. Meters are left alone.
    Returns the dropped (dropped key, kept key) pairs.
    """
    involved = {
        k
        for k, a in active_policies.items()
        if not a.fixed_extent
        and (k in opened or any(collide(k, o) for o in opened if o in active_policies))
    }
    ranked = sorted(
        involved,
        key=lambda k: (
            policy_priority(active_policies[k].policy),
            not active_policies[k].explicit,
            k,
        ),
    )
    kept: list[str] = []
    dropped = []
    for k in ranked:
        a = active_policies[k]
        winner = next(
            (
                w
                for w in kept
                if (k in opened or w in opened)
                and collide(k, w)
                and not are_companions(
                    k, a.source, w, active_policies[w].source, bundles
                )
            ),
            None,
        )
        if winner is None:
            kept.append(k)
        else:
            active_policies.pop(k)
            dropped.append((k, winner))
    return dropped


def _as_events(events: "pd.DataFrame | Iterable[Event]") -> list[Event]:
    if not isinstance(events, pd.DataFrame):
        return list(events)
    has = {c: c in events.columns for c in ("source", "fixed_extent", "explicit")}
    out = []
    for row in events.itertuples(index=False):
        out.append(
            Event(
                row.type,
                row.id,
                row.policy,
                row.direction,
                row.source if has["source"] else None,
                bool(has["fixed_extent"] and row.fixed_extent),
                bool(row.explicit) if has["explicit"] else True,
            )
        )
    return out


def source_bundles(events: "pd.DataFrame | Iterable[Event]") -> Dict[Any, set[str]]:
    """Policy keys emitted by each source in the event log.

    A source is a meter, or a sign and arrow pair (see `build_events`): the
    policies read from one sign in one direction are halves of one regulation
    and never collide with each other.
    """
    bundles: Dict[Any, set[str]] = defaultdict(set)
    for event in _as_events(events):
        if event.type == "arrow" and not _is_missing(event.source):
            bundles[event.source].add(_policy_and_key(event)[1])
    return bundles


def _stop_colliding(
    active_policies: Dict[str, _ActivePolicy],
    group: list[dict],
    bundles: Dict[Any, set[str]],
) -> list[tuple[str, str]]:
    """Remove active policies that collide with any arrow of a sign location.

    Meters have a fixed extent (their start and end come from meter zone data,
    not from arrows), so they are neither stopped nor stop others: meter
    endpoints do not line up with sign poles reliably enough to act as
    boundaries. An active policy is also kept when the location restates it
    (an equivalent policy is among the arrows), or when the colliding arrow's
    policy belongs to the same sign bundle as the active policy. Returns the
    stopped (active key, incoming key) pairs.
    """
    incoming_keys = {g["key"] for g in group}
    stopped = []
    for key, active in list(active_policies.items()):
        if active.fixed_extent or key in incoming_keys:
            continue
        companions = bundles.get(active.source, set())
        for g in group:
            if g["fixed_extent"] or g["key"] in companions:
                continue
            a, b = (key, g["key"]) if key < g["key"] else (g["key"], key)
            if keys_collide(a, b):
                active_policies.pop(key)
                stopped.append((key, g["key"]))
                break
    return stopped


PASS_COLUMNS = [
    "segment",
    "policy",
    "priority",
    "key",
    "run",
    "explicit",
    "fixed_extent",
    "source",
]


def run_policy_pass(
    events_df: "pd.DataFrame | Iterable[Event]", stop_on_collision: bool = True
) -> pd.DataFrame:
    """Runs a directional pass to determine active policies for each segment.

    Policies are identified by their regulation (see `policy_key`), so a
    TOWARD arrow closes an equivalent policy opened by another sign.

    The arrow events between two segments form one group: every pole on a
    segment boundary sits at the same point of the blockface, and the order
    of locations within a boundary carries no meaning. A group is handled in
    order: TOWARD arrows close their policies; with `stop_on_collision`, every
    active policy that collides with any arrow of the group stops (policies
    opened in the same group are exempt, so a split pole, such as
    "2 hr <-" next to "resident only ->", opens both sides); then AWAY arrows
    open theirs, and among colliding policies opened at the group the stricter
    one is kept.

    Args:
        events_df: Ordered 'segment' and 'arrow' events, as a DataFrame with
            columns ['type', 'id', 'policy', 'direction'] and optionally
            'source' (the sign or meter that emitted the arrow),
            'fixed_extent' (True for meters, which are never stopped) and
            'explicit' (False when the sign had no arrow; defaults to True),
            or as a list of `Event`.
        stop_on_collision: Stop active policies at colliding signs.

    Returns:
        pd.DataFrame: One row per (segment, active policy) with columns
            PASS_COLUMNS; 'run' identifies one opening of a policy in the pass.
    """
    events = _as_events(events_df)
    return pd.DataFrame(run_pass(events, stop_on_collision), columns=PASS_COLUMNS)


def _locations(group: list[dict]) -> str:
    return ",".join(dict.fromkeys(str(g["id"]) for g in group))


def run_pass(
    events: list[Event],
    stop_on_collision: bool = True,
    bundles: Mapping[Any, set[str]] | None = None,
) -> list[dict]:
    """`run_policy_pass` on a list of events, returning row dicts."""
    results: list[dict] = []
    active_policies: Dict[str, _ActivePolicy] = {}
    if bundles is None:
        bundles = source_bundles(events) if stop_on_collision else {}
    run_ids = iter(range(1_000_000_000))

    def flush(group: list[dict]) -> None:
        for g in group:
            if g["direction"] == Direction.TOWARD:
                active_policies.pop(g["key"], None)
        if stop_on_collision and active_policies:
            for active_key, incoming_key in _stop_colliding(
                active_policies, group, bundles
            ):
                logger.debug(
                    f"Stopped {active_key} at boundary {_locations(group)} "
                    f"(collides with {incoming_key})"
                )
        opened = set()
        for g in group:
            if g["direction"] == Direction.AWAY:
                previous = active_policies.get(g["key"])
                active_policies[g["key"]] = _ActivePolicy(
                    g["policy"],
                    g["source"],
                    g["fixed_extent"],
                    explicit=g["explicit"] or bool(previous and previous.explicit),
                    run=next(run_ids),
                )
                opened.add(g["key"])
        if stop_on_collision and opened:
            for dropped, kept in _resolve_same_pole(active_policies, opened, bundles):
                logger.debug(
                    f"Dropped {dropped} at boundary {_locations(group)} "
                    f"(stricter {kept} opens at the same boundary)"
                )

    group: list[dict] = []
    for event in events:
        if event.type == "arrow":
            policy, key = _policy_and_key(event)
            group.append(
                {
                    "id": event.id,
                    "key": key,
                    "policy": policy,
                    "direction": event.direction,
                    "source": event.source,
                    "fixed_extent": bool(event.fixed_extent),
                    "explicit": bool(event.explicit),
                }
            )
            continue

        if group:
            flush(group)
            group = []
        if event.type == "segment":
            for key, active in active_policies.items():
                priority = (
                    active.policy.get("priority")
                    if isinstance(active.policy, dict)
                    else None
                )
                results.append(
                    {
                        "segment": event.id,
                        "policy": active.policy,
                        "priority": priority,
                        "key": key,
                        "run": active.run,
                        "explicit": active.explicit,
                        "fixed_extent": active.fixed_extent,
                        "source": active.source,
                    }
                )

    return results


def reverse_events(events: list[Event]) -> list[Event]:
    """The event log seen against traffic: reversed, with arrows flipped."""
    flip = {Direction.TOWARD: Direction.AWAY, Direction.AWAY: Direction.TOWARD}
    return [
        e._replace(direction=flip.get(e.direction, e.direction))
        for e in reversed(events)
    ]


def generate_event_log(
    df_block: pd.DataFrame,
    df_location_policies: "pd.DataFrame | Mapping[Any, list[LocationPolicy]]",
    is_left_side_oneway: bool,
    feature_lookup: Dict[uuid.UUID, str],
) -> pd.DataFrame:
    """Sequences physical assets and curb segments into an ordered table.

    Args:
        df_block: Dataframe of segments for a specific blockface.
        df_location_policies: Merged dataframe of locations, signs,
            meters, and policies, or its `build_location_index`.
        is_left_side_oneway: Boolean indicating if the blockface is
            one-way w/ signs on LHS.
        feature_lookup: A mapping of asset_location_id to feature_type
            (e.g., 'fire_hydrant', 'bus_stop').

    Returns:
        pd.DataFrame: A table of events with columns
            [type, id, policy, direction, source, fixed_extent, explicit], where
            source is the sign or meter that emitted an arrow, fixed_extent
            marks meter arrows, whose start and end are given rather than
            inferred, and explicit is False for signs without an arrow.
    """
    index = (
        build_location_index(df_location_policies)
        if isinstance(df_location_policies, pd.DataFrame)
        else df_location_policies
    )
    events = build_events(
        df_block.to_dict("records"), index, is_left_side_oneway, feature_lookup
    )
    return pd.DataFrame([e[:7] for e in events], columns=EVENT_COLUMNS)


def build_events(
    block_rows: list[dict],
    location_index: Mapping[Any, list[LocationPolicy]],
    is_left_side_oneway: bool,
    feature_lookup: Mapping[Any, str],
) -> list[Event]:
    """`generate_event_log` on segment row dicts (ordered by segment_seq)."""
    events: list[Event] = []
    toward, away = Direction.TOWARD, Direction.AWAY
    left = toward if is_left_side_oneway else away
    right = away if is_left_side_oneway else toward

    def add_location(loc: object) -> None:
        for p in location_index.get(loc, ()):
            # A sign without an arrow applies both ways, but only by inference.
            arrow = p.arrow
            explicit = not _is_missing(arrow)
            if not explicit or arrow == "both":
                directions = (toward, away)
            elif arrow == "left":
                directions = (left,)
            elif arrow == "right":
                directions = (right,)
            elif arrow == toward or arrow == away:
                directions = (arrow,)
            else:
                raise ValueError(f"Unknown policy_arrow value: {arrow}")
            # Policies of one sign form a bundle (see `source_bundles`) only
            # when they point the same way: "<- 2 hr" and "resident only ->"
            # on one sign are separate regulations that meet at the pole.
            source = p.source
            if not p.fixed_extent and not _is_missing(source):
                source = (source, arrow if explicit else None)
            for direction in directions:
                events.append(
                    Event(
                        "arrow",
                        loc,
                        p.policy,
                        direction,
                        source,
                        p.fixed_extent,
                        explicit,
                        p.key,
                    )
                )

    flag_fire_hydrant = False
    flag_bus_stop = False

    for index, row in enumerate(block_rows):
        upstream, downstream = row["upstream_loc_list"], row["downstream_loc_list"]
        # Handle segments without any associated asset
        if upstream is None and downstream is None:
            events.append(Event("segment", row["segment_id"], explicit=False))
            continue

        # Process Upstream (Start of block logic)
        if index == 0 and upstream:
            for loc in upstream:
                add_location(loc)

        # Process Segment
        events.append(Event("segment", row["segment_id"], explicit=False))

        # Process Downstream
        if not downstream:
            continue
        for loc in downstream:
            feature = feature_lookup.get(loc, "")
            # Fire hydrants and bus stops alternate between opening and closing
            if feature == "fire_hydrant":
                direction = toward if flag_fire_hydrant else away
                events.append(
                    Event("arrow", loc, FIRE_HYDRANT_POLICY, direction, loc, False)
                )
                flag_fire_hydrant = not flag_fire_hydrant
            elif feature == "bus_stop":
                direction = toward if flag_bus_stop else away
                events.append(
                    Event("arrow", loc, BUS_STOP_POLICY, direction, loc, False)
                )
                flag_bus_stop = not flag_bus_stop
            else:
                add_location(loc)

    return events
