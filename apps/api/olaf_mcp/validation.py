"""Validace vstupů a výstupů nástrojů podle omezené podmnožiny JSON Schema.

Podporuje jen klíčová slova, která nástroje OLAF potřebují. Schéma vstupu
se kontroluje už při registraci nástroje: každý řetězec musí mít
``maxLength``, každé číslo rozsah, každé pole ``maxItems`` a každý objekt
``additionalProperties: false``. Chybové zprávy obsahují jen cestu k poli,
nikdy hodnotu z požadavku.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

_TYPES = {"object", "string", "integer", "number", "boolean", "array", "null"}
_KEYWORDS = {
    "type", "properties", "required", "additionalProperties", "enum", "minLength",
    "maxLength", "pattern", "minimum", "maximum", "minItems", "maxItems", "items",
    "uniqueItems", "description", "title", "default", "format",
}
MAX_STRING_LIMIT = 10_000
MAX_ARRAY_LIMIT = 500


class SchemaError(ValueError):
    """Chybně definované schéma nástroje (chyba programátora)."""


class ValidationError(ValueError):
    def __init__(self, path: str, problem: str) -> None:
        self.path = path or "arguments"
        self.problem = problem
        super().__init__(f"{self.path}: {problem}")


def _types(schema: dict) -> set[str]:
    declared = schema.get("type")
    if isinstance(declared, list):
        return set(declared)
    return {declared} if declared else set()


def check_schema(schema: dict, *, strict: bool = True, path: str = "$") -> None:
    """Ověří, že schéma používá jen podporovaná slova a (strict) má limity."""
    if not isinstance(schema, dict):
        raise SchemaError(f"{path}: schema must be an object")
    unknown = set(schema) - _KEYWORDS
    if unknown:
        raise SchemaError(f"{path}: unsupported keywords {sorted(unknown)}")
    types = _types(schema)
    if not types or not types <= _TYPES:
        raise SchemaError(f"{path}: missing or unsupported type")
    if "pattern" in schema:
        re.compile(schema["pattern"])
    if "object" in types:
        if strict and schema.get("additionalProperties", True) is not False:
            raise SchemaError(f"{path}: objects must set additionalProperties false")
        for name, sub in schema.get("properties", {}).items():
            check_schema(sub, strict=strict, path=f"{path}.{name}")
        missing = set(schema.get("required", [])) - set(schema.get("properties", {}))
        if missing:
            raise SchemaError(f"{path}: required names unknown properties {sorted(missing)}")
    if "array" in types:
        if strict and not 0 < schema.get("maxItems", 0) <= MAX_ARRAY_LIMIT:
            raise SchemaError(f"{path}: arrays need maxItems (1-{MAX_ARRAY_LIMIT})")
        if "items" not in schema:
            raise SchemaError(f"{path}: arrays need items")
        check_schema(schema["items"], strict=strict, path=f"{path}[]")
    needs_length = strict and "string" in types and "enum" not in schema
    if needs_length and not 0 < schema.get("maxLength", 0) <= MAX_STRING_LIMIT:
        raise SchemaError(f"{path}: strings need maxLength (1-{MAX_STRING_LIMIT})")
    needs_range = strict and types & {"integer", "number"} and "enum" not in schema
    if needs_range and ("minimum" not in schema or "maximum" not in schema):
        raise SchemaError(f"{path}: numbers need minimum and maximum")


def _type_matches(value: Any, type_name: str) -> bool:
    if type_name == "object":
        return isinstance(value, dict)
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "number":
        if isinstance(value, float) and not math.isfinite(value):
            return False
        return isinstance(value, int | float) and not isinstance(value, bool)
    if type_name == "null":
        return value is None
    return False


def validate(schema: dict, value: Any, path: str = "") -> None:
    types = _types(schema)
    if types and not any(_type_matches(value, t) for t in types):
        raise ValidationError(path, f"expected {' or '.join(sorted(types))}")
    if "enum" in schema and not any(
        type(value) is type(option) and value == option for option in schema["enum"]
    ):
        raise ValidationError(path, "value is not one of the allowed options")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise ValidationError(path, f"must have at least {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise ValidationError(path, f"must have at most {schema['maxLength']} characters")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise ValidationError(path, "has an invalid format")
    if isinstance(value, int | float) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ValidationError(path, f"must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValidationError(path, f"must be at most {schema['maximum']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise ValidationError(path, f"must have at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ValidationError(path, f"must have at most {schema['maxItems']} items")
        if schema.get("uniqueItems"):
            seen = [json.dumps(v, sort_keys=True) for v in value]
            if len(seen) != len(set(seen)):
                raise ValidationError(path, "items must be unique")
        for index, item in enumerate(value):
            validate(schema.get("items", {}), item, f"{path}[{index}]")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                raise ValidationError(f"{path}.{name}" if path else name, "is required")
        if schema.get("additionalProperties", True) is False:
            extra = set(value) - set(properties)
            if extra:
                raise ValidationError(path, "contains unexpected fields")
        for name, sub in properties.items():
            if name in value:
                validate(sub, value[name], f"{path}.{name}" if path else name)
