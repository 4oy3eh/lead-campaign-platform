"""The models offered per provider, with their list prices: data, not logic.

The settings offer these in the model list of an entry (the field stays
editable, so a newer model id can be typed in); the first model of a
provider marked ``default`` is preselected for a new entry. Prices are US
dollars per million tokens, from the providers' price pages; None where no
price was verified yet.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Model:
    """One offered model.

    Attributes:
        provider: ``"gemini"``, ``"openai"`` or ``"claude"``.
        id: The model id the API takes.
        input_usd: Price per million input tokens, None when not verified.
        output_usd: Price per million output tokens, None when not verified.
        default: Preselected for a new entry of this provider.
    """

    provider: str
    id: str
    input_usd: float | None
    output_usd: float | None
    default: bool = False


MODELS: tuple[Model, ...] = (
    Model("gemini", "gemini-3.1-flash-lite", 0.25, 1.50, default=True),
    # Serves the requests for gemini-2.5-flash since 2026-12-01, at its price.
    Model("gemini", "gemini-3.5-flash-lite", 0.30, 2.50),
    Model("gemini", "gemini-pro-latest", None, None),
    Model("openai", "gpt-6-luna", 0.10, 0.50, default=True),
    Model("claude", "claude-haiku-5-5", 0.10, 0.50, default=True),
    Model("claude", "claude-sonnet-5-5", 2.00, 10.00),
    Model("claude", "claude-opus-5-5", 4.00, 20.00),
)


def models(provider: str) -> list[Model]:
    """The offered models of *provider*, in list order."""
    return [model for model in MODELS if model.provider == provider]


def default_model(provider: str) -> str:
    """The model id preselected for a new entry of *provider*.

    Raises:
        KeyError: The provider has no models in the catalog.
    """
    for model in models(provider):
        if model.default:
            return model.id
    raise KeyError(provider)
