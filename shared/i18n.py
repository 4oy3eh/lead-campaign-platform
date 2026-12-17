"""Translations: the UI text for a key in the current language.

Keys are dotted paths into ``translations/<lang>.json``. Code passes the
generated constants from :mod:`shared.i18n_keys` (``K.templates.save_all``)
rather than strings; ``test/test_translations.py`` enforces that, and that
every key exists in both languages.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from shared.paths import get_resource_path

logger = logging.getLogger(__name__)


class TranslationManager:
    """Loads the translation files and looks keys up in the current language.

    Usage:
        i18n = get_i18n()
        i18n.set_language("de")
        text = i18n.t(K.dashboard.title)  # "Übersicht"
    """

    def __init__(self, translations_dir: str = "translations") -> None:
        """Load every ``<lang>.json`` in *translations_dir*; English is active.

        Args:
            translations_dir: The folder holding the translation files.
        """
        self.translations_dir = Path(translations_dir)
        self.current_language = "en"
        self.translations: dict[str, dict] = {}
        self.load_translations()
        logger.info("Translation manager initialized (default: %s)", self.current_language)

    def load_translations(self) -> None:
        """Read each translation file; a broken one is logged and skipped."""
        if not self.translations_dir.exists():
            logger.warning("Translations directory not found: %s", self.translations_dir)
            self.translations = {"en": {}, "de": {}}
            return
        for file_path in self.translations_dir.glob("*.json"):
            try:
                self.translations[file_path.stem] = json.loads(
                    file_path.read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                logger.exception("Failed to load %s", file_path)

    def set_language(self, lang_code: str) -> None:
        """Switch the current language; an unknown code keeps the current one.

        Args:
            lang_code: A language code such as ``"en"`` or ``"de"``.
        """
        if lang_code not in self.translations:
            logger.warning(
                "Language '%s' not available, keeping '%s'", lang_code, self.current_language
            )
            return
        self.current_language = lang_code
        logger.info("Language changed to: %s", lang_code)

    def get_language(self) -> str:
        """Return the current language code."""
        return self.current_language

    def t(self, key: str, **kwargs: object) -> str:
        """Translate *key*; fall back to English, then to the key itself.

        Args:
            key: A translation key, normally a constant from ``shared.i18n_keys.K``.
            **kwargs: Values for the ``str.format()`` placeholders in the text.

        Returns:
            The translated text, formatted when *kwargs* are given.
        """
        translation = self._get_nested(self.translations.get(self.current_language, {}), key)
        if translation is None:
            translation = self._get_nested(self.translations.get("en", {}), key)
        if translation is None:
            logger.warning("Translation missing: %s", key)
            return key
        if not kwargs:
            return translation
        try:
            return translation.format(**kwargs)
        except KeyError:
            logger.warning("Translation formatting error for '%s'", key, exc_info=True)
            return translation

    @staticmethod
    def _get_nested(data: dict, key: str) -> str | None:
        """Look a dotted key up in a nested dict.

        Args:
            data: One parsed translation file.
            key: A dotted key, e.g. ``"dashboard.title"``.

        Returns:
            The string at that path, or None when it is missing or not a string.
        """
        value: object = data
        for part in key.split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value if isinstance(value, str) else None


_i18n_instance: TranslationManager | None = None


def get_i18n() -> TranslationManager:
    """Return the process-wide translation manager, created on first use."""
    global _i18n_instance
    if _i18n_instance is None:
        _i18n_instance = TranslationManager(str(get_resource_path("translations")))
    return _i18n_instance


def tr(key: str, **kwargs: object) -> str:
    """Translate *key* in the current language; short for ``get_i18n().t``.

    Args:
        key: A translation key, normally a constant from ``shared.i18n_keys.K``.
        **kwargs: Values for the ``str.format()`` placeholders in the text.

    Returns:
        The translated text.
    """
    return get_i18n().t(key, **kwargs)
