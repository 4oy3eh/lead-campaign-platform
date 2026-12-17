"""Which prompt file a provider gets.

All prompts live in ``prompts/``. A provider that needs other wording gets an
override of the same name in its own folder (``prompts/openai/<name>``,
``prompts/claude/<name>``); without one it gets the common file. Gemini
always gets the common file. No override exists yet.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from shared.paths import get_resource_path

#: Folder of a provider's overrides, below the folder of the common file.
PROVIDER_DIRS = {"openai": "openai", "claude": "claude"}


def resolve(path: str | Path, provider: str) -> Path:
    """The prompt file for *provider*.

    Args:
        path: The common file, as the config names it (``prompts/x.txt``)
            or absolute.
        provider: ``"gemini"``, ``"openai"`` or ``"claude"``.

    Returns:
        The provider's override when it exists, else the common file.
    """
    common = Path(path) if Path(path).is_absolute() else get_resource_path(str(path))
    folder = PROVIDER_DIRS.get(provider)
    if folder:
        override = common.parent / folder / common.name
        if override.is_file():
            return override
    return common


def load(path: str | Path, provider: str) -> str:
    """The text of the prompt file for *provider* (see :func:`resolve`).

    Raises:
        OSError: The file cannot be read.
    """
    return resolve(path, provider).read_text(encoding="utf-8")


def fill(template: str, values: Mapping[str, str]) -> str:
    """Put *values* into their ``{name}`` slots.

    Plain replacement, not ``str.format``: prompts contain JSON examples
    whose braces must stay.
    """
    for name, value in values.items():
        template = template.replace("{" + name + "}", value)
    return template
