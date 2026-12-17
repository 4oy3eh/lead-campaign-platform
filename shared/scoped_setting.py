#!/usr/bin/env python3
"""One place that says where a setting lives and which layer wins.

A campaign setting can be answered by three layers, in this order:

1. the **run** — the settings frozen when a campaign was scheduled, so a queued
   run keeps the values it was created with even if the profile changes;
2. the **firm** — ``profiles/<name>/profile.json``;
3. the **app** — ``config.json``.

Before this module every setting spelled that ladder out at its call site, and
the copies had drifted: ``_resolve_pdf_dir`` existed three times, the
``silent_bcc`` fallback three times, the Gemini key merge twice, and
``terminlink`` resolved four ways with three different policies. One of those
policies was wrong and put one firm's booking link into another firm's letter.

**What "unset" means is the whole problem**, and it is not the same for every
setting, which is why it is a hook rather than a rule:

===================  ==========================================================
``terminlink``       key presence. An empty link is a legitimate choice and
                     profiles are created carrying one, so falling through on
                     an empty string reaches the *active* profile's link.
``pdf_count``        ``is None``. Zero means "attach no PDFs" and must not
                     fall through to the firm default of two.
``lead_mode``        truthiness, then :func:`shared.lead_mode.normalize`, which
                     degrades anything unknown to the strict default.
``silent_bcc``       truthiness — an empty list inherits the global monitoring
                     address.
``email_subject``    truthiness, and **never** consults the app layer: a
                     subject belongs to the firm that sends it.
===================  ==========================================================

Deliberately free of Qt and of the database, and of every project import but
the settings models, so config, UI, controllers and workers can all agree on it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

from shared.app_config import AppConfig, ConfigSection

__all__ = [
    "UNSET",
    "ScopedSetting",
    "absent_only",
    "absent_or_none",
    "absent_or_falsy",
]


class _Unset:
    """The absence of a key, distinct from any value a key could hold."""

    _instance: Optional["_Unset"] = None

    def __new__(cls) -> "_Unset":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "UNSET"

    def __bool__(self) -> bool:
        return False


#: Returned by a layer that does not carry the key at all.
UNSET = _Unset()


def absent_only(value: Any) -> bool:
    """Unset only when the key is absent — any stored value wins, empty included."""
    return value is UNSET


def absent_or_none(value: Any) -> bool:
    """Unset when absent or explicitly null. Keeps 0 and "" as real answers."""
    return value is UNSET or value is None


def absent_or_falsy(value: Any) -> bool:
    """Unset when absent, null, empty or zero. The common case."""
    return value is UNSET or not value


def _identity(value: Any) -> Any:
    return value


@dataclass(frozen=True)
class ScopedSetting:
    """Where one setting lives, and how its layers are reconciled.

    Attributes:
        name: Human-readable name, used in messages and as a registry key.
        run_key: Key inside a frozen ``campaign_settings`` snapshot, or None
            when a run cannot carry this setting.
        profile_path: Path inside ``profile.json``, or None when the setting is
            app-wide only.
        config_path: Path inside ``config.json``, or None when the app layer
            must **never** answer — a firm's subject and booking link are not
            the app's to supply.
        default: The answer when no layer has one.
        normalize: Applied to whatever wins, including the default.
        is_unset: Decides whether a layer's value counts as an answer. See the
            module docstring for why this differs per setting.
    """

    name: str
    default: Any
    run_key: Optional[str] = None
    profile_path: Optional[Tuple[str, ...]] = None
    config_path: Optional[Tuple[str, ...]] = None
    normalize: Callable[[Any], Any] = _identity
    is_unset: Callable[[Any], bool] = absent_or_falsy

    def resolve(
        self,
        *,
        run: Optional[Dict[str, Any]] = None,
        profile: Optional[Dict[str, Any]] = None,
        config: AppConfig | Dict[str, Any] | None = None,
    ) -> Any:
        """Return the effective value: run → firm → app → default.

        Args:
            run: A campaign's frozen settings, flat.
            profile: The firm's ``profile.json`` contents, nested.
            config: The app's settings (``ConfigManager.settings``) or the
                same as nested dicts.

        Returns:
            The first layer's answer that :attr:`is_unset` accepts, normalised.
        """
        for value in self._candidates(run, profile, config):
            if not self.is_unset(value):
                return self.normalize(value)
        return self.normalize(self.default)

    def layer_of(
        self,
        *,
        run: Optional[Dict[str, Any]] = None,
        profile: Optional[Dict[str, Any]] = None,
        config: AppConfig | Dict[str, Any] | None = None,
    ) -> str:
        """Name the layer that answers, for logs and for the UI's scope hints.

        Returns:
            One of ``"run"``, ``"firm"``, ``"app"`` or ``"default"``.
        """
        names = ("run", "firm", "app")
        for name, value in zip(names, self._candidates(run, profile, config)):
            if not self.is_unset(value):
                return name
        return "default"

    def _candidates(self, run, profile, config):
        """Yield each layer's raw value in precedence order, UNSET when absent."""
        yield (
            _dig(run, (self.run_key,)) if self.run_key is not None else UNSET
        )
        yield (
            _dig(profile, self.profile_path)
            if self.profile_path is not None else UNSET
        )
        yield (
            _dig(config, self.config_path)
            if self.config_path is not None else UNSET
        )


def _dig(
    source: AppConfig | Dict[str, Any] | None, path: Optional[Tuple[str, ...]]
) -> Any:
    """Walk *path* through sections and dicts, returning UNSET at the first gap."""
    if source is None or not path:
        return UNSET
    node: Any = source
    for key in path:
        if isinstance(node, dict):
            node = node.get(key, UNSET)
        elif isinstance(node, ConfigSection):
            node = getattr(node, key, UNSET)
        else:
            return UNSET
    return node


@dataclass(frozen=True)
class SettingsRegistry:
    """Every overridable setting, so the set can be enumerated rather than
    rediscovered by grepping. The UI's scope badges and the settings-inventory
    test both read it."""

    settings: Dict[str, ScopedSetting] = field(default_factory=dict)

    def add(self, setting: ScopedSetting) -> ScopedSetting:
        self.settings[setting.name] = setting
        return setting

    def __iter__(self):
        return iter(self.settings.values())

    def __getitem__(self, name: str) -> ScopedSetting:
        return self.settings[name]

    def __contains__(self, name: str) -> bool:
        return name in self.settings
