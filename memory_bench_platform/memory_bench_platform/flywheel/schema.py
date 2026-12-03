"""Strict JSON and packaged, offline-only schema validation for flywheel archives."""
from __future__ import annotations

from datetime import datetime
from functools import lru_cache
import hashlib
from importlib.resources import files
import json
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from referencing import Registry, Resource


_SCHEMAS = (
    "deployment-context.schema.json",
    "metric-snapshot.schema.json",
    "compare-result.schema.json",
    "findings.schema.json",
    "baseline.schema.json",
)


def _check_keys(value: object) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError("invalid_json_value")
            _check_keys(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _check_keys(child)


def canonical_json(value: object) -> str:
    """Serialize UTF-8 JSON deterministically, rejecting nonfinite or invalid values."""
    try:
        _check_keys(value)
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False)
        encoded.encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ValueError("invalid_json_value") from None
    return encoded


def sha256_json(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _is_datetime(value: object) -> bool:
    if not isinstance(value, str):
        return True  # JSON schema's type constraint handles non-string values.
    return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None


@lru_cache(maxsize=1)
def _validators() -> dict[str, Draft202012Validator]:
    schemas = {name: json.loads(files("schemas").joinpath(name).read_text(encoding="utf-8"))
               for name in _SCHEMAS}
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas.values()
    )
    checker = FormatChecker()
    # jsonschema's optional date-time validator is not installed by its base extra.
    checker.checks("date-time", raises=ValueError)(_is_datetime)
    return {name: Draft202012Validator(schema, registry=registry, format_checker=checker)
            for name, schema in schemas.items()}


def validate_document(payload: dict, schema_name: str) -> None:
    """Validate an archive with local resources; errors never echo payload content."""
    if schema_name not in _SCHEMAS:
        raise ValueError("unknown_schema")
    canonical_json(payload)
    try:
        _validators()[schema_name].validate(payload)
    except ValidationError:
        raise ValueError("invalid_document") from None


def validate_definition(payload: dict, schema_name: str, definition: str) -> None:
    """Validate a declared control against an existing offline contract definition."""
    if schema_name not in _SCHEMAS:
        raise ValueError("unknown_schema")
    validator = _validators()[schema_name]
    if definition not in validator.schema.get("$defs", {}):
        raise ValueError("unknown_definition")
    canonical_json(payload)
    try:
        validator.evolve(schema={"$ref": validator.schema["$id"] + "#/$defs/" + definition}).validate(payload)
    except ValidationError:
        raise ValueError("invalid_document") from None


def write_document(path: Path, payload: dict, schema_name: str) -> None:
    """Validate and serialize before creating directories or opening the target."""
    validate_document(payload, schema_name)
    encoded = canonical_json(payload) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(encoded, encoding="utf-8")
