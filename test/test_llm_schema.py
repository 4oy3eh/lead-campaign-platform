"""One answer schema per task, rendered per provider.

A task defines its schema once: a Gemini ``response_schema`` dict (OpenAPI
subset, upper-case types) or a pydantic model. Gemini gets it unchanged; OpenAI
(strict ``json_schema``) and Claude (``output_config.format``) get plain JSON
Schema that their strict modes accept: lower-case types, every property
required, no extra properties, no keywords they refuse.
"""

from __future__ import annotations

from typing import Literal, Optional

import pytest
from pydantic import BaseModel, Field

from shared.llm.schema import for_provider, strip_fences

_REFUSED_KEYWORDS = {"minimum", "maximum", "minLength", "maxLength", "default", "title",
                     "nullable", "$defs", "$ref", "format", "pattern"}


class _Result(BaseModel):
    id: int = Field(description="Company ID")
    gender: Optional[Literal["Herr", "Frau"]] = Field(description="or null")
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = ""


class _Batch(BaseModel):
    results: list[_Result]


_GEMINI_DICT = {
    "type": "OBJECT",
    "properties": {
        "impressum_url": {"type": "STRING", "nullable": True},
        "category": {"type": "STRING", "enum": ["Bau", "unknown"]},
        "tags": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["category"],
}


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


@pytest.mark.parametrize("schema", [_GEMINI_DICT, _Batch])
def test_gemini_gets_the_schema_unchanged(schema):
    assert for_provider(schema, "gemini") is schema


@pytest.mark.parametrize("provider", ["openai", "claude"])
@pytest.mark.parametrize("schema", [_GEMINI_DICT, _Batch, _Result])
def test_openai_and_claude_get_strict_json_schema(schema, provider: str):
    rendered = for_provider(schema, provider)
    assert rendered["type"] == "object"
    for node in _walk(rendered):
        assert not _REFUSED_KEYWORDS & node.keys(), node
        if node.get("type") == "object" or "properties" in node:
            assert node["additionalProperties"] is False
            assert sorted(node["required"]) == sorted(node["properties"])
        types = node.get("type")
        for name in types if isinstance(types, list) else [types] if types else []:
            assert name == name.lower()


def test_a_gemini_nullable_becomes_a_null_type():
    rendered = for_provider(_GEMINI_DICT, "openai")
    assert rendered["properties"]["impressum_url"]["type"] == ["string", "null"]
    assert rendered["properties"]["category"] == {"type": "string", "enum": ["Bau", "unknown"]}
    assert rendered["properties"]["tags"] == {"type": "array", "items": {"type": "string"}}


def test_a_pydantic_model_is_inlined_with_its_optional_and_enum():
    rendered = for_provider(_Batch, "claude")
    item = rendered["properties"]["results"]["items"]
    assert item["properties"]["id"] == {"type": "integer", "description": "Company ID"}
    gender = item["properties"]["gender"]
    assert {"type": "null"} in gender["anyOf"]
    assert {"enum": ["Herr", "Frau"], "type": "string"} in gender["anyOf"]


def test_the_task_schema_is_not_changed_by_rendering():
    before = repr(_GEMINI_DICT)
    for_provider(_GEMINI_DICT, "openai")
    assert repr(_GEMINI_DICT) == before


def test_a_root_that_is_no_object_is_refused():
    with pytest.raises(ValueError):
        for_provider({"type": "ARRAY", "items": {"type": "STRING"}}, "openai")


def test_no_schema_stays_none():
    assert for_provider(None, "claude") is None


def test_an_unknown_provider_is_refused():
    with pytest.raises(ValueError):
        for_provider(_GEMINI_DICT, "mistral")


@pytest.mark.parametrize(("text", "expected"), [
    ('{"a": 1}', '{"a": 1}'),
    ('```json\n{"a": 1}\n```', '{"a": 1}'),
    ('```\n{"a": 1}\n```\n', '{"a": 1}'),
    ("plain text", "plain text"),
])
def test_code_fences_around_a_json_answer_are_removed(text: str, expected: str):
    assert strip_fences(text) == expected
