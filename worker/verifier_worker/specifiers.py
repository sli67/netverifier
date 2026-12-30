"""Encode literal device names only at the Batfish query boundary."""

import json
import re
from typing import Any


def node(name: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", name):
        return name
    return json.dumps(name, ensure_ascii=False)


def arguments(values: dict[str, Any], devices: set[str]) -> dict[str, Any]:
    """Preserve user expressions and regexes. Only rewrite known literal names."""
    out = dict(values)
    for key, value in values.items():
        if key == "pathConstraints" and isinstance(value, dict):
            out[key] = arguments(value, devices)
        if not isinstance(value, str):
            continue
        if key in {"nodes", "remoteNodes", "nodeSpecifier", "startLocation", "endLocation",
                   "transitLocations", "forbiddenLocations", "interfaces"} and value in devices:
            out[key] = node(value)
        elif key in {"startLocation", "endLocation", "interfaces"}:
            match = re.fullmatch(r"(@enter\()?([^\[\]]+)(\[[^\]]+\]\)?)", value)
            if match and match[2] in devices:
                out[key] = (match[1] or "") + node(match[2]) + match[3]
    return out
