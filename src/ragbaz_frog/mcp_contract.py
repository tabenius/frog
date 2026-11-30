"""Language-neutral tool contract; Python and Dash consume the same JSON bytes."""
from __future__ import annotations

import copy
import json
import uuid
from importlib.resources import files


def contract() -> dict:
    return json.loads(files("ragbaz_frog").joinpath("mcp_contract.json").read_text())


def shared_specs() -> list[dict]:
    catalog = contract()
    defaults = dict(catalog["readAnnotations"])
    specs = []
    for tool in catalog["tools"]:
        spec = copy.deepcopy(tool)
        annotations = spec.pop("annotations", defaults)
        specs.append(dict(spec, annotations=dict(annotations)))
    return specs


def validate_arguments(name: str, args: object) -> None:
    """Validate the small JSON Schema vocabulary used by the shared contract.

    Kept dependency-free for Frog's legacy stdio path. Contract tests refuse
    schema vocabulary outside this subset, rather than silently ignoring it.
    The SDK also validates the same JSON Schema on its official transport.
    """
    spec = next((tool for tool in shared_specs() if tool["name"] == name), None)
    if spec is None:
        return
    schema = spec["inputSchema"]
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    if set(args) - set(schema["properties"]):
        raise ValueError("unknown arguments")
    if set(schema.get("required", [])) - set(args):
        raise ValueError("missing required arguments")
    for key, value in args.items():
        rule = schema["properties"][key]
        declared = rule["type"]
        types = declared if isinstance(declared, list) else [declared]
        type_ok = (
            ("string" in types and isinstance(value, str))
            or ("boolean" in types and isinstance(value, bool))
            or ("integer" in types and isinstance(value, int) and not isinstance(value, bool))
            or ("array" in types and isinstance(value, list))
        )
        if not type_ok:
            raise ValueError(f"{key} must be one of {', '.join(types)}")
        if "array" in types:
            item_type = rule.get("items", {}).get("type")
            if item_type == "string" and not all(isinstance(item, str) for item in value):
                raise ValueError(f"{key} must contain only strings")
        if "enum" in rule and value not in rule["enum"]:
            raise ValueError(f"unsupported {key}")
        if "minimum" in rule and value < rule["minimum"]:
            raise ValueError(f"{key} is too small")
        if "maximum" in rule and value > rule["maximum"]:
            raise ValueError(f"{key} is too large")
        if rule.get("format") == "uuid" and isinstance(value, str):
            parsed = uuid.UUID(value)
            if str(parsed) != value.lower() or (parsed.int not in (0, (1 << 128) - 1) and parsed.version not in range(1, 9)):
                raise ValueError(f"invalid {key}")
