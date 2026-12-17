"""One answer schema per task, rendered for each provider.

A task defines its answer schema once, the way the Gemini code always did: a
``response_schema`` dict (Google's OpenAPI subset: upper-case types,
``nullable``) or a pydantic model. :func:`for_provider` turns it into what each
provider takes:

* Gemini: the schema itself (the SDK reads both forms);
* OpenAI (strict ``json_schema``) and Claude (``output_config.format``): plain
  JSON Schema in the subset their strict modes accept. Every object lists all
  its properties as required and allows no others; types are lower-case;
  ``nullable`` becomes a ``null`` type; references are inlined; keywords the
  strict modes refuse (numeric and length bounds, defaults, titles, formats)
  are dropped. The caller still validates the answer against its own schema,
  so a dropped bound is checked there.
"""

from __future__ import annotations

import copy
from typing import Any

#: JSON Schema keywords kept for OpenAI and Claude; any other is dropped.
_KEPT = frozenset({"type", "properties", "items", "required", "enum", "description",
                   "anyOf", "const"})
_PROVIDERS = frozenset({"gemini", "openai", "claude"})


def for_provider(schema: Any, provider: str) -> Any:
    """The answer schema in the form *provider* takes.

    Args:
        schema: A Gemini ``response_schema`` dict or a pydantic model class;
            None for no schema.
        provider: ``"gemini"``, ``"openai"`` or ``"claude"``.

    Returns:
        *schema* itself for Gemini, a strict JSON Schema dict for the others,
        None without a schema.

    Raises:
        ValueError: An unknown provider, or a schema whose root is no object
            (the strict modes take objects only).
    """
    if provider not in _PROVIDERS:
        raise ValueError(f"unknown provider {provider!r}")
    if schema is None or provider == "gemini":
        return schema
    plain = _json_schema(schema)
    strict = _strict(plain, plain.get("$defs", {}))
    if strict.get("type") != "object":
        raise ValueError("an answer schema must be an object at its root")
    return strict


def _json_schema(schema: Any) -> dict:
    """A JSON Schema dict of a pydantic model, or a copy of a schema dict."""
    if hasattr(schema, "model_json_schema"):
        return schema.model_json_schema()
    if isinstance(schema, dict):
        return copy.deepcopy(schema)
    raise TypeError(f"an answer schema is a dict or a pydantic model, not {type(schema)}")


def _strict(node: dict, defs: dict) -> dict:
    """*node* in the strict subset, recursively, with references inlined."""
    ref = node.get("$ref")
    if isinstance(ref, str):
        return _strict({**defs[ref.rsplit("/", 1)[-1]], **{k: v for k, v in node.items()
                                                          if k != "$ref"}}, defs)
    out = {key: value for key, value in node.items() if key in _KEPT}
    if isinstance(out.get("type"), str):
        out["type"] = out["type"].lower()
    if node.get("nullable") is True and isinstance(out.get("type"), str):
        out["type"] = [out["type"], "null"]
    if "properties" in out:
        out["properties"] = {name: _strict(child, defs)
                             for name, child in out["properties"].items()}
        out["type"] = "object"
        out["required"] = list(out["properties"])
        out["additionalProperties"] = False
    if isinstance(out.get("items"), dict):
        out["items"] = _strict(out["items"], defs)
    if "anyOf" in out:
        out["anyOf"] = [_strict(choice, defs) for choice in out["anyOf"]]
    return out


def strip_fences(text: str) -> str:
    """A JSON answer without the Markdown code fence a model may put around it.

    Args:
        text: The answer text.

    Returns:
        The text inside a fence that encloses the whole answer, else *text*.
    """
    stripped = text.strip()
    if not (stripped.startswith("```") and stripped.endswith("```")
            and len(stripped) >= 6):
        return text
    inner = stripped[3:-3]
    first_line, _, rest = inner.partition("\n")
    return (rest if first_line.strip().isalpha() or not first_line.strip() else inner).strip()
