"""Value types and keys shared by the digest and the code that reads it.

Kept free of digest logic so a module that only needs a shape, an endpoint key or
a field marker does not import the digest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Final, Literal

from graftpunk.har.graphql import ANONYMOUS_OPERATION
from graftpunk.har.paths import holds_an_id, keys_are_ids

__all__ = [
    "INTERNAL",
    "OMIT_EMPTY",
    "SHAPE_MAX_DEPTH",
    "SHAPE_MAX_KEYS",
    "RowRef",
    "ShapeNode",
    "endpoint_key",
    "shape_of",
]

INTERNAL = "internal"
"""The dataclass field metadata key marking a field that is a lookup for code, not
part of the digest a reader sees: ``render_json`` skips a field that carries it."""

OMIT_EMPTY = "omit_empty"
"""The dataclass field metadata key marking a field ``render_json`` leaves out while
it holds an empty value: a field added for a finding most runs do not have, so a
run without that finding renders as it did before the field existed."""

SHAPE_MAX_DEPTH: Final = 3
SHAPE_MAX_KEYS: Final = 12


@dataclass(frozen=True)
class ShapeNode:
    """The shape of one JSON value: its kind, and (for objects/arrays) its children.

    ``kind="unavailable"`` is the one node that is not a JSON value: it marks a
    JSON response whose shape could not be read (see
    :data:`SHAPE_UNAVAILABLE` and :data:`SHAPE_TOO_DEEP`), distinct from
    ``shape=None``, which means the endpoint does not return JSON at all.
    """

    kind: Literal["object", "array", "string", "number", "boolean", "null", "unavailable"]
    children: dict[str, ShapeNode] | None = None  # objects: key -> node, at most SHAPE_MAX_KEYS
    item: ShapeNode | None = None  # arrays: the first element's node
    truncated: bool = False  # keys beyond the cap or depth beyond the cap were dropped
    # An unavailable node only: the body was nested past the JSON parser's limit,
    # not too large. Left out of --json while False, so every other node renders
    # as it did before the field existed.
    too_deep: bool = field(default=False, metadata={OMIT_EMPTY: True})


@dataclass(frozen=True)
class RowRef:
    """Where one digest row sits: its position in the digest's endpoint list, the
    index of its fixture entry (None when it has none), and its endpoint key."""

    position: int
    fixture_entry_index: int | None
    key: str


def endpoint_key(method: str, template: str, operation: str = "") -> str:
    """``METHOD template``, plus `` (Operation)`` for a GraphQL operation (#367);
    the anonymous one reads ``(anonymous)``."""
    if not operation:
        return f"{method} {template}"
    label = operation if operation == ANONYMOUS_OPERATION else f"({operation})"
    return f"{method} {template} {label}"


_ID_KEY = "{key}"


def shape_of(
    value: Any,
    depth: int = 0,
    *,
    max_keys: int | None = SHAPE_MAX_KEYS,
    max_depth: int | None = SHAPE_MAX_DEPTH,
) -> ShapeNode:
    """The shape of *value* to *max_depth*, an object keeping its first *max_keys*
    keys. The caps are for display; None lifts either, for a caller that compares two
    shapes, and a value nested past Python's recursion limit then raises
    ``RecursionError``."""
    too_deep = max_depth is not None and depth >= max_depth
    if isinstance(value, dict):
        if too_deep:
            return ShapeNode(kind="object", truncated=bool(value))
        # A key holding an id (a map keyed by account or order ids) is data, not
        # a field: every such key becomes one "{key}", whose shape is the first
        # such sibling's. A map whose keys are ids as a group (keys_are_ids) has
        # every key replaced.
        children: dict[str, ShapeNode] = {}
        map_of_ids = keys_are_ids(value)
        for key, child in value.items():
            name = _ID_KEY if map_of_ids or holds_an_id(key) else key
            if name not in children:
                children[name] = shape_of(child, depth + 1, max_keys=max_keys, max_depth=max_depth)
        truncated = max_keys is not None and len(children) > max_keys
        kept = dict(list(children.items())[:max_keys])
        return ShapeNode(kind="object", children=kept, truncated=truncated)
    if isinstance(value, list):
        if too_deep:
            return ShapeNode(kind="array", truncated=bool(value))
        item = (
            shape_of(value[0], depth + 1, max_keys=max_keys, max_depth=max_depth) if value else None
        )
        return ShapeNode(kind="array", item=item)
    if isinstance(value, bool):
        return ShapeNode(kind="boolean")
    if isinstance(value, (int, float)):
        return ShapeNode(kind="number")
    if isinstance(value, str):
        return ShapeNode(kind="string")
    return ShapeNode(kind="null")
