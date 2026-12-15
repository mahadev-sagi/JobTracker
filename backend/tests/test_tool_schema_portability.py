"""Tool schemas sent to the LLM must stay inside Gemini's OpenAPI subset.

Regression: production returned 503 because Gemini answered 400 to the raw
Pydantic schemas ($defs/$ref, anyOf null, additionalProperties, empty object).
"""

import json

from src.assistant.agent import AGENT_TOOL_SCHEMAS

FORBIDDEN = {"$ref", "$defs", "anyOf", "oneOf", "allOf", "additionalProperties",
             "default", "title", "format", "maxLength", "minLength", "minimum", "maximum"}


def _keys(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _keys(value)
    elif isinstance(node, list):
        for item in node:
            yield from _keys(item)


def test_no_unsupported_keywords():
    for tool in AGENT_TOOL_SCHEMAS:
        params = tool["function"].get("parameters", {})
        # Property *names* are fine; only schema keywords matter.
        bad = {k for k in _keys(params) if k in FORBIDDEN}
        assert not bad, f"{tool['function']['name']}: {bad}"


def test_shape_preserved():
    by_name = {t["function"]["name"]: t["function"] for t in AGENT_TOOL_SCHEMAS}
    assert set(by_name) == {"find_applications", "get_application_timeline",
                            "get_stats", "search_documents"}
    status = by_name["find_applications"]["parameters"]["properties"]["status"]
    assert status["type"] == "string" and "OFFERED" in status["enum"]
    assert by_name["get_application_timeline"]["parameters"]["required"] == ["application_id"]
    assert "parameters" not in by_name["get_stats"]  # no empty OBJECT
    for fn in by_name.values():
        assert "user_id" not in json.dumps(fn)
