"""Offline zero-dependency Draft 2020-12 validator for the bundled v1 policy schema."""

from __future__ import annotations

import functools
import json
import math
import re
from collections.abc import Mapping
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import cast

_SUPPORTED_SCHEMA_KEYWORDS: frozenset[str] = frozenset(
    {
        "$schema",
        "$id",
        "title",
        "description",
        "$defs",
        "$ref",
        "oneOf",
        "type",
        "const",
        "enum",
        "required",
        "properties",
        "additionalProperties",
        "minProperties",
        "items",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minLength",
        "pattern",
        "minimum",
        "maximum",
        "exclusiveMinimum",
    }
)


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_non_finite_constant(token: str) -> object:
    raise ValueError(f"Non-finite JSON constant {token!r} is not permitted")


def load_strict_json_object(path: Path | Traversable) -> Mapping[str, object]:
    """Read a JSON object while rejecting duplicate keys and NaN/Infinity literals."""
    raw: object = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_non_finite_constant,
    )
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: policy document must be a JSON object")
    return cast(Mapping[str, object], raw)


def _check_schema_keywords(node: Mapping[str, object]) -> None:
    unknown = set(node) - _SUPPORTED_SCHEMA_KEYWORDS
    if unknown:
        raise ValueError(
            f"Unsupported policy schema keywords: {', '.join(sorted(unknown))}"
        )
    defs = node.get("$defs")
    if isinstance(defs, Mapping):
        for sub in defs.values():
            if isinstance(sub, Mapping):
                _check_schema_keywords(cast(Mapping[str, object], sub))
    one_of = node.get("oneOf")
    if isinstance(one_of, list):
        for sub in one_of:
            if isinstance(sub, Mapping):
                _check_schema_keywords(cast(Mapping[str, object], sub))
    props = node.get("properties")
    if isinstance(props, Mapping):
        for sub in props.values():
            if isinstance(sub, Mapping):
                _check_schema_keywords(cast(Mapping[str, object], sub))
    addl = node.get("additionalProperties")
    if isinstance(addl, Mapping):
        _check_schema_keywords(cast(Mapping[str, object], addl))
    items = node.get("items")
    if isinstance(items, Mapping):
        _check_schema_keywords(cast(Mapping[str, object], items))


@functools.lru_cache(maxsize=4)
def _parse_bundled_schema(schema_text: str, source_label: str) -> Mapping[str, object]:
    raw: object = json.loads(
        schema_text,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_non_finite_constant,
    )
    if not isinstance(raw, dict):
        raise ValueError(f"{source_label}: policy document must be a JSON object")
    schema = cast(Mapping[str, object], raw)
    _check_schema_keywords(schema)
    return schema


def _load_bundled_schema(schema_path: Path | Traversable) -> Mapping[str, object]:
    return _parse_bundled_schema(
        schema_path.read_text(encoding="utf-8"), str(schema_path)
    )


@functools.lru_cache(maxsize=32)
def _compile_pattern(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)


def _json_type_of(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite number {value!r} is not permitted")
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, Mapping):
        return "object"
    raise ValueError(f"Unsupported JSON value type {type(value).__name__}")


def _json_equal(a: object, b: object) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    if type(a) is not type(b):
        return False
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(
            _json_equal(x, y) for x, y in zip(a, b, strict=True)
        )
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        if set(a.keys()) != set(b.keys()):
            return False
        return all(_json_equal(a[k], b[k]) for k in a)
    return a == b


def _resolve_ref(root: Mapping[str, object], ref: str) -> Mapping[str, object]:
    prefix = "#/$defs/"
    if not ref.startswith(prefix):
        raise ValueError(f"Unsupported schema $ref {ref!r}")
    name = ref[len(prefix) :]
    defs = root.get("$defs")
    if not isinstance(defs, Mapping) or name not in defs:
        raise ValueError(f"Missing schema definition {name!r}")
    target = defs[name]
    if not isinstance(target, Mapping):
        raise ValueError(f"Schema definition {name!r} is not an object")
    return cast(Mapping[str, object], target)


def _validate_node(
    root: Mapping[str, object],
    node: Mapping[str, object],
    value: object,
    path: str,
) -> None:
    ref = node.get("$ref")
    if isinstance(ref, str):
        _validate_node(root, _resolve_ref(root, ref), value, path)

    actual_type = _json_type_of(value)

    declared_type = node.get("type")
    if declared_type is not None:
        allowed = (
            [declared_type]
            if isinstance(declared_type, str)
            else cast(list[str], declared_type)
        )
        matched_type = actual_type in allowed or (
            actual_type == "integer" and "number" in allowed
        )
        if not matched_type:
            raise ValueError(f"{path}: expected type {allowed!r}, got {actual_type!r}")

    if "const" in node and not _json_equal(value, node["const"]):
        raise ValueError(f"{path}: expected const {node['const']!r}, got {value!r}")

    if "enum" in node:
        allowed_values = cast(list[object], node["enum"])
        if not any(_json_equal(value, candidate) for candidate in allowed_values):
            raise ValueError(f"{path}: value {value!r} is not in allowed enum")

    if actual_type == "string":
        text = cast(str, value)
        min_length = node.get("minLength")
        if isinstance(min_length, int) and len(text) < min_length:
            raise ValueError(
                f"{path}: string length {len(text)} is below minimum {min_length}"
            )
        pattern = node.get("pattern")
        if isinstance(pattern, str) and _compile_pattern(pattern).search(text) is None:
            raise ValueError(f"{path}: string {text!r} does not match {pattern!r}")

    elif actual_type in {"integer", "number"}:
        num = float(cast(int | float, value))
        minimum = node.get("minimum")
        if isinstance(minimum, (int, float)) and num < float(minimum):
            raise ValueError(f"{path}: value {value!r} is below minimum {minimum!r}")
        maximum = node.get("maximum")
        if isinstance(maximum, (int, float)) and num > float(maximum):
            raise ValueError(f"{path}: value {value!r} exceeds maximum {maximum!r}")
        exclusive_min = node.get("exclusiveMinimum")
        if isinstance(exclusive_min, (int, float)) and num <= float(exclusive_min):
            raise ValueError(f"{path}: value {value!r} must be > {exclusive_min!r}")

    elif actual_type == "array":
        arr = cast(list[object], value)
        min_items = node.get("minItems")
        if isinstance(min_items, int) and len(arr) < min_items:
            raise ValueError(
                f"{path}: array length {len(arr)} is below minItems {min_items}"
            )
        max_items = node.get("maxItems")
        if isinstance(max_items, int) and len(arr) > max_items:
            raise ValueError(
                f"{path}: array length {len(arr)} exceeds maxItems {max_items}"
            )
        if node.get("uniqueItems") is True:
            for idx, item in enumerate(arr):
                for prev in arr[:idx]:
                    if _json_equal(prev, item):
                        raise ValueError(
                            f"{path}[{idx}]: duplicate array item {item!r}"
                        )
        item_schema = node.get("items")
        if isinstance(item_schema, Mapping):
            item_node = cast(Mapping[str, object], item_schema)
            for idx, item in enumerate(arr):
                _validate_node(root, item_node, item, f"{path}[{idx}]")

    elif actual_type == "object":
        obj = cast(Mapping[str, object], value)
        min_props = node.get("minProperties")
        if isinstance(min_props, int) and len(obj) < min_props:
            raise ValueError(
                f"{path}: object has {len(obj)} properties, below minProperties {min_props}"
            )
        required = node.get("required")
        if isinstance(required, list):
            for req_key in cast(list[str], required):
                if req_key not in obj:
                    raise ValueError(f"{path}: missing required property {req_key!r}")
        props = node.get("properties")
        props_map = (
            cast(Mapping[str, object], props) if isinstance(props, Mapping) else {}
        )
        addl = node.get("additionalProperties", True)
        for key in sorted(obj):
            val = obj[key]
            prop_path = f"{path}.{key}"
            if key in props_map:
                prop_node = cast(Mapping[str, object], props_map[key])
                _validate_node(root, prop_node, val, prop_path)
            elif addl is False:
                raise ValueError(f"{path}: unknown property {key!r}")
            elif isinstance(addl, Mapping):
                _validate_node(root, cast(Mapping[str, object], addl), val, prop_path)

    one_of = node.get("oneOf")
    if isinstance(one_of, list):
        matches = 0
        first_error: ValueError | None = None
        matched_kind_error: ValueError | None = None
        doc_kind = value.get("kind") if isinstance(value, Mapping) else None
        for branch_raw in one_of:
            branch = cast(Mapping[str, object], branch_raw)
            try:
                _validate_node(root, branch, value, path)
                matches += 1
            except ValueError as exc:
                if first_error is None:
                    first_error = exc
                if doc_kind is not None and matched_kind_error is None:
                    target = (
                        _resolve_ref(root, cast(str, branch["$ref"]))
                        if isinstance(branch.get("$ref"), str)
                        else branch
                    )
                    target_props = target.get("properties")
                    if isinstance(target_props, Mapping):
                        kind_prop = target_props.get("kind")
                        if isinstance(kind_prop, Mapping) and _json_equal(
                            doc_kind, kind_prop.get("const")
                        ):
                            matched_kind_error = exc
        if matches != 1:
            if matches == 0:
                if matched_kind_error is not None:
                    raise matched_kind_error
                if first_error is not None:
                    raise first_error
            raise ValueError(
                f"{path}: document matched {matches} oneOf branches (expected 1)"
            )


def validate_policy_document(
    document: Mapping[str, object],
    *,
    schema_path: Path | Traversable,
    expected_kind: str,
    source_label: str,
) -> Mapping[str, object]:
    """Validate a raw policy document against the bundled offline v1 schema."""
    root = _load_bundled_schema(schema_path)
    try:
        _validate_node(root, root, document, "$")
    except ValueError as exc:
        raise ValueError(f"{source_label}: {exc}") from exc
    if document.get("schema_version") != 1:
        raise ValueError(
            f"{source_label}: unsupported schema_version {document.get('schema_version')!r}"
        )
    if document.get("kind") != expected_kind:
        raise ValueError(
            f"{source_label}: expected kind {expected_kind!r}, got {document.get('kind')!r}"
        )
    return document
