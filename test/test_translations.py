#!/usr/bin/env python3
"""The translation files, the generated key constants, and how code uses them.

``TranslationManager.t`` never fails on a bad key: it falls back to English,
then renders the dotted key itself. So a key forgotten in ``de.json`` shows
English to a German-only customer, and a key missing everywhere shows
``profile_manager.ses_absent`` as a label. These tests make each of those a
failure, and keep the key set exact: code names keys only through the
generated ``shared.i18n_keys.K``, every constant it names exists, and every
key in the files is used somewhere.

Run:
    python -m pytest test/test_translations.py -v
"""

import ast
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test import source_files  # noqa: E402 - imported after the sys.path insert

ROOT = Path(__file__).parent.parent
TRANSLATIONS = ROOT / "translations"
LANGUAGES = ("en", "de")
# Top-level folders of the repository that are not application code.
NOT_APP = {"research", "scripts", "test", "eval", "data"}


def _load(lang: str) -> dict:
    return json.loads((TRANSLATIONS / f"{lang}.json").read_text(encoding="utf-8"))


def _flatten(data: dict, prefix: str = "") -> dict:
    """Dotted key -> value, the shape ``i18n.t`` looks keys up by."""
    flat = {}
    for key, value in data.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{path}."))
        else:
            flat[path] = value
    return flat


@pytest.mark.parametrize("lang", LANGUAGES)
def test_each_file_is_valid_json(lang):
    assert isinstance(_load(lang), dict)


def test_both_languages_carry_the_same_keys():
    en = set(_flatten(_load("en")))
    de = set(_flatten(_load("de")))

    only_en = sorted(en - de)
    only_de = sorted(de - en)
    assert not only_en and not only_de, (
        "translation keys have drifted — a key missing from de.json renders "
        "English without any warning:\n"
        f"  only in en.json: {only_en}\n"
        f"  only in de.json: {only_de}"
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_every_value_is_a_string(lang):
    """``_get_nested`` returns None for a non-string and the key renders raw."""
    bad = {k: type(v).__name__ for k, v in _flatten(_load(lang)).items()
           if not isinstance(v, str)}

    assert not bad, f"{lang}.json has non-string values: {bad}"


def test_placeholders_match_between_the_languages():
    """A German string missing a ``{name}`` the code substitutes would either
    swallow the value or raise through ``str.format``."""
    en = _flatten(_load("en"))
    de = _flatten(_load("de"))
    pattern = re.compile(r"\{([a-z_][a-z0-9_]*)\}")

    mismatched = {}
    for key, value in en.items():
        if key not in de:
            continue
        expected = set(pattern.findall(value))
        actual = set(pattern.findall(de[key]))
        if expected != actual:
            mismatched[key] = (sorted(expected), sorted(actual))

    assert not mismatched, (
        "placeholders differ between en and de (key: [en], [de]):\n  "
        + "\n  ".join(f"{k}: {v[0]} vs {v[1]}" for k, v in mismatched.items())
    )


def _generator():
    """Import ``scripts/gen_i18n_keys.py`` (a script, not a package)."""
    path = ROOT / "scripts" / "gen_i18n_keys.py"
    spec = importlib.util.spec_from_file_location("gen_i18n_keys", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _python_files(include_tests: bool = False):
    """Parsed application modules (and tests, if asked) as (path, tree).

    Only the files git tracks (``test/source_files.py``): a walk of the
    checkout would list ``.venv`` and the real ``profiles/``.
    """
    skip = NOT_APP - {"test"} if include_tests else NOT_APP
    for path in source_files.python_files():
        relative = path.relative_to(source_files.ROOT)
        if relative.parts[0] in skip:
            continue
        yield relative, ast.parse(path.read_text(encoding="utf-8-sig"))


def _key_constants(tree):
    """Every ``K.<section>.<name>`` in *tree* as (line, section, name)."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "K"
        ):
            yield node.lineno, node.value.attr, node.attr


def test_generated_key_module_is_current():
    """``shared/i18n_keys.py`` is what the generator makes from ``en.json``."""
    generator = _generator()
    expected = generator.render(generator.load("en"))
    actual = generator.TARGET.read_text(encoding="utf-8")

    assert actual == expected, (
        "shared/i18n_keys.py is out of date: run python scripts/gen_i18n_keys.py"
    )


def test_translation_calls_take_key_constants():
    """``t("a.b")`` or ``t(f"a.{x}")`` would bypass the key check below."""
    offenders = []
    for path, tree in _python_files():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in ("t", "tr") and isinstance(node.args[0], (ast.Constant, ast.JoinedStr)):
                offenders.append(f"{path}:{node.lineno}")

    assert not offenders, (
        "pass a constant from shared.i18n_keys.K, not a string:\n  " + "\n  ".join(offenders)
    )


def test_every_key_constant_exists():
    """A misspelt ``K.x.y`` would only raise when that code path runs."""
    from shared.i18n_keys import K

    missing = [
        f"{path}:{line}: K.{section}.{name}"
        for path, tree in _python_files(include_tests=True)
        for line, section, name in _key_constants(tree)
        if not hasattr(getattr(K, section, None), name)
    ]

    assert not missing, "unknown translation keys:\n  " + "\n  ".join(missing)


def test_every_translation_is_used():
    """A key no code names is dead text that still has to be translated."""
    generator = _generator()
    used = {
        (section, name)
        for _path, tree in _python_files()
        for _line, section, name in _key_constants(tree)
    }
    unused = [
        ".".join(path)
        for path in generator.key_paths(generator.load("en"))
        if tuple(generator.attribute_name(part) for part in path) not in used
    ]

    assert not unused, "translation keys no application code uses:\n  " + "\n  ".join(unused)
