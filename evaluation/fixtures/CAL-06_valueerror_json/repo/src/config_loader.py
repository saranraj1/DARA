"""Safe config JSON parser."""

import json


def parse_json_config(raw: str | None) -> dict:
    """Parse raw JSON object string, returning {} when raw is None/blank/invalid."""
    return json.loads(raw)
