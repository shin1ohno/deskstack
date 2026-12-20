"""Validator for the JSON Schema subset fixed in contracts/conventions.md.

Only the keywords listed in ALLOWED_KEYWORDS are understood. A schema that
uses any other keyword is a contract error (see `check_schema`), so a
validator that silently ignores a keyword can never pass an instance.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_DIR = REPO_ROOT / "contracts" / "schemas"

# Keywords the validator enforces.
VALIDATION_KEYWORDS = frozenset({
    "type", "required", "properties", "additionalProperties", "enum", "const",
    "items", "minItems", "maxItems", "minLength", "maxLength", "pattern",
    "minimum", "maximum", "format", "$ref", "x-discriminator",
})
# Keywords that carry no validation meaning.
ANNOTATION_KEYWORDS = frozenset({"$id", "$schema", "$defs", "title", "description"})
ALLOWED_KEYWORDS = VALIDATION_KEYWORDS | ANNOTATION_KEYWORDS

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}

# RFC 3339 date-time with a mandatory offset (conventions.md, "Time").
_DATE_TIME = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")


class SchemaError(ValueError):
    """An instance does not match its schema. `errors` lists every problem."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@lru_cache(maxsize=None)
def load_schema(name: str) -> dict:
    """Load `contracts/schemas/<name>.schema.json`."""
    return json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text(encoding="utf-8"))


def schema_names() -> list[str]:
    return sorted(p.name[: -len(".schema.json")] for p in SCHEMA_DIR.glob("*.schema.json"))


def is_date_time(value: str) -> bool:
    if not _DATE_TIME.match(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def validate(instance, schema: dict, root: dict | None = None) -> list[str]:
    """Return a list of error strings; an empty list means valid."""
    errors: list[str] = []
    _validate(instance, schema, root if root is not None else schema, "$", errors)
    return errors


def _resolve(ref: str, root: dict) -> dict:
    if not ref.startswith("#/"):
        raise KeyError(f"non-local $ref {ref}")
    node = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def _validate(value, schema: dict, root: dict, path: str, errors: list[str]) -> None:
    if "$ref" in schema:
        _validate(value, _resolve(schema["$ref"], root), root, path, errors)

    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        if not any(_TYPES[t](value) for t in types):
            errors.append(f"{path}: expected {expected}")
            return

    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: must equal {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in {schema['enum']}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: shorter than {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: does not match {schema['pattern']}")
        if schema.get("format") == "date-time" and not is_date_time(value):
            errors.append(f"{path}: not an RFC 3339 date-time with offset")

    if _TYPES["number"](value):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above {schema['maximum']}")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: more than {schema['maxItems']} items")
        if "items" in schema:
            for i, item in enumerate(value):
                _validate(item, schema["items"], root, f"{path}[{i}]", errors)

    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required {key!r}")
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in props:
                _validate(item, props[key], root, f"{path}.{key}", errors)
            elif extra is False:
                errors.append(f"{path}: unexpected property {key!r}")
            elif isinstance(extra, dict):
                _validate(item, extra, root, f"{path}.{key}", errors)
        disc = schema.get("x-discriminator")
        if disc is not None:
            target = disc["mapping"].get(value.get(disc["property"]))
            if target is not None:
                _validate(value, _resolve(target, root), root, path, errors)


def check_schema(schema: dict, name: str = "schema") -> list[str]:
    """Check that a schema uses only the subset and that every local reference resolves."""
    errors: list[str] = []
    _check_node(schema, schema, name, errors)
    return errors


def _check_node(node, root: dict, path: str, errors: list[str]) -> None:
    if not isinstance(node, dict):
        errors.append(f"{path}: schema node is not an object")
        return
    for key, value in node.items():
        here = f"{path}/{key}"
        if key not in ALLOWED_KEYWORDS:
            errors.append(f"{here}: keyword outside the subset")
            continue
        if key == "type":
            for t in value if isinstance(value, list) else [value]:
                if t not in _TYPES:
                    errors.append(f"{here}: unknown type {t!r}")
        elif key == "format" and value != "date-time":
            errors.append(f"{here}: only format date-time is supported")
        elif key == "pattern":
            try:
                re.compile(value)
            except re.error as exc:
                errors.append(f"{here}: bad pattern ({exc})")
        elif key == "$ref":
            _check_ref(value, root, here, errors)
        elif key == "x-discriminator":
            if not isinstance(value, dict) or set(value) != {"property", "mapping"}:
                errors.append(f"{here}: needs exactly property and mapping")
                continue
            for tag, ref in value["mapping"].items():
                _check_ref(ref, root, f"{here}/mapping/{tag}", errors)
        elif key in ("properties", "$defs"):
            for sub, subschema in value.items():
                _check_node(subschema, root, f"{here}/{sub}", errors)
        elif key == "items" or (key == "additionalProperties" and isinstance(value, dict)):
            _check_node(value, root, here, errors)


def _check_ref(ref, root: dict, path: str, errors: list[str]) -> None:
    try:
        target = _resolve(ref, root)
    except (KeyError, TypeError):
        errors.append(f"{path}: unresolved reference {ref!r}")
        return
    if not isinstance(target, dict):
        errors.append(f"{path}: reference {ref!r} is not a schema")
