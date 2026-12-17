"""Reusable campaign filter widget embedded in SendingTab and ContactFormsTab.

Provides geographic, industry, and quality filters for company selection:
    - Countries: tag-based autocomplete (ISO-2 codes, same UX as City/Industry)
    - PLZ list: exact codes or wildcard patterns (* = one char, % = any sequence)
    - City: autocomplete tag-based, queried live from the database
    - Industry: autocomplete tag-based, queried live from the database
    - Require CEO name + gender
    - Skip already contacted: optionally re-allow after N months

Each City / Industry / Country tag is a LIKE pattern internally, but
country tags are normalised to clean ISO codes in get_filters().
Selecting "★ All matching 'Büro'" produces ``%Büro%``; selecting a
specific value produces that exact string.
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from ui.widgets.no_scroll_spinbox import NoScrollSpinBox

from database.dedup_settings import DeduplicationSettings
from database.filter_engine import EngineParams, FilterEngine
from shared.foerder_plz import FOERDER_PLZ_80, foerder_plz_80_text
from shared.i18n import tr
from shared.i18n_keys import K
from shared import wz_taxonomy
from shared.lead_mode import DEFAULT_LEAD_MODE, is_email_only, requires_website
from shared.wz_assignment import DEFAULT_MATCH, MATCH_ANY
from ui.theme import ThemeManager
from ui.widgets.tag_input_widget import TagInputWidget

logger = logging.getLogger(__name__)

def wz_error_text(error: str) -> str:
    """Translated reason for a broken WZ assignment.

    Args:
        error: One of :data:`shared.wz_assignment.ERRORS`.

    Returns:
        The reason in the UI language; the raw value for an unknown one.
    """
    keys = {
        "corrupt_file": K.wz_tree.invalid_corrupt_file,
        "malformed_section": K.wz_tree.invalid_malformed_section,
        "unknown_codes": K.wz_tree.invalid_unknown_codes,
        "unreadable": K.wz_tree.invalid_unreadable,
    }
    return tr(keys[error]) if error in keys else error


def _parse_list(text: str) -> list[str]:
    """Split a comma- or newline-separated string into a cleaned list."""
    parts: list[str] = []
    for item in text.replace("\n", ",").split(","):
        item = item.strip()
        if item:
            parts.append(item)
    return parts


def _parse_plz(text: str) -> list[str]:
    """Split postal code text into a list of non-empty entries.

    Accepts exact codes (10115) or LIKE patterns using ``*`` (one character)
    and ``%`` (any sequence): ``10***`` → ``10___`` matches 10000–10999.

    Args:
        text: Raw field content with comma- or newline-separated codes/patterns.

    Returns:
        List of stripped, non-empty strings with ``*`` normalised to ``_``.
    """
    return [e.replace("*", "_") for e in _parse_list(text) if e]


# Joined once at import: the preset checkbox compares the PLZ field against
# this string on every keystroke to tell "the whole subsidy area" apart from
# "the subsidy area minus the three codes I just deleted".
_FOERDER_PLZ_TEXT = foerder_plz_80_text()

#: Returns ``(reserved, locked)`` company IDs — see
#: :meth:`CampaignFilterWidget.set_held_ids_provider`.
HeldIdsProvider = Callable[[], tuple[frozenset[int], frozenset[int]]]


class CampaignFilterWidget(QGroupBox):
    """Compact filter panel for campaign company selection.

    Signals:
        filters_changed: Emitted when any filter value changes.
        load_requested:  Emitted when the Load button is clicked.
    """

    filters_changed = pyqtSignal()
    load_requested = pyqtSignal(int, dict)  # (limit, filters)
    refresh_data_requested = pyqtSignal()   # reload filter engine from DB
    review_groups_requested = pyqtSignal()  # open the name-group review dialog
    wz_edit_requested = pyqtSignal()        # open the WZ tab for this profile

    def __init__(self, parent: QWidget | None = None, show_wz: bool = True) -> None:
        """Build the filter box.

        Args:
            parent: Optional Qt parent.
            show_wz: Show the profile's WZ industries row and apply them. False
                for the contact-forms tab, whose load takes the companies this
                profile already e-mailed (chosen through the e-mail filter,
                WZ included) and ignores this widget's filters.
        """
        super().__init__(tr(K.campaign_filter.title), parent)
        self._show_wz = show_wz
        self._db: object | None = None
        self._engine: FilterEngine | None = None
        self._campaign_type: str = 'email'
        self._profile_name: str | None = None
        self._profile_display_name: str | None = None
        # The profile's WZ 2025 target industries: owned by the profile and
        # edited in the WZ tab, shown here read-only, never saved in get_state.
        self._wz_codes: list[str] = []
        self._wz_match: str = DEFAULT_MATCH
        # Non-empty when the profile's WZ section could not be read: the WZ
        # rule then excludes everything (see shared.wz_assignment.ERRORS).
        self._wz_error: str = ""
        # Lead mode of the active profile. Not a filter the user edits here —
        # it belongs to the profile — but it decides whether a company needs a
        # website, so the count and the Load list both follow it.
        self._lead_mode: str = DEFAULT_LEAD_MODE
        # IDs confirmed in the name-group review dialog; empty until the user
        # opens it and ticks something.
        self._manual_excluded_ids: frozenset[int] = frozenset()
        # What was in the PLZ field before the subsidy-area preset filled it,
        # so switching the preset off gives the user their own codes back.
        self._plz_manual: str = ""
        # Returns (reserved, locked): the IDs Load leaves out on top of the
        # filter rules. None = the count ignores them.
        self._held_ids_provider: HeldIdsProvider | None = None
        self._build_ui()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_db(self, db: object) -> None:
        """Attach a DB manager for autocomplete suggestions in tag inputs.

        Args:
            db: Database whose ``companies.get_distinct_values()`` serves suggestions.
        """
        self._db = db
        self._countries.set_db(db, "country")
        self._city.set_db(db, "city")
        self._industry.set_db(db, "industry")
        self._industry_exclude.set_db(db, "industry")
        self._source.set_db(db, "source")

    def set_engine(self, engine: FilterEngine) -> None:
        """Attach the in-memory filter engine and refresh counts immediately.

        Call this after ``set_db()`` whenever the engine is loaded or reloaded.

        Args:
            engine: Loaded ``FilterEngine`` instance.
        """
        self._engine = engine
        self._update_counts()

    def set_held_ids_provider(self, provider: HeldIdsProvider | None) -> None:
        """Make the count leave out the same held companies the Load button does.

        Without this the label counts companies that a scheduled campaign has
        reserved or a running campaign is holding; Load then silently returns
        fewer than the label promised.

        Args:
            provider: Called on every count refresh; returns ``(reserved,
                locked)`` company IDs. Reserved IDs enter the engine as a rule,
                locked IDs are taken off its result — the same split the load
                path uses. ``None`` stops excluding them.
        """
        self._held_ids_provider = provider
        self._update_counts()

    def set_mode(
        self,
        campaign_type: str,
        profile_name: str | None = None,
        profile_display_name: str | None = None,
    ) -> None:
        """Configure campaign type and profile for accurate company counting.

        Must be called after set_db() whenever the active profile changes.

        Args:
            campaign_type: 'email' or 'forms' — determines which DB conditions apply.
            profile_name: Profile UUID for per-profile sent-exclusion tracking.
            profile_display_name: Human-readable profile name shown in the skip-this label.
        """
        self._campaign_type = campaign_type
        self._profile_name = profile_name
        self._profile_display_name = profile_display_name
        if profile_display_name:
            self._skip_this_chk.setText(
                tr(K.campaign_filter.skip_this_profile)
                + f" ({profile_display_name})"
            )
        self._update_counts()

    def set_locked_wz(self, codes: list[str], match: str, error: str = "") -> None:
        """Show the profile's WZ 2025 target industries as a read-only filter.

        The codes come from the profile (WZ tab), not from this widget: they
        enter :meth:`get_filters` but never :meth:`get_state`, so a profile's
        saved filter state cannot override its assignment.

        Args:
            codes: Assigned codes of any level; empty = all industries.
            match: ``'primary'`` or ``'any'``.
            error: Non-empty when the profile's assignment is broken; then
                no company qualifies and the row says why.

        Ignored when the widget was built with ``show_wz=False``.
        """
        if not self._show_wz:
            return
        self._wz_codes = [] if error else list(codes)
        self._wz_match = match
        self._wz_error = error
        self._render_wz_row()
        self._update_counts()

    def _render_wz_row(self) -> None:
        """Fill the WZ row's chip text and tooltip from the locked codes."""
        if self._wz_error:
            self._wz_chips.setText(tr(K.campaign_filter.wz_invalid).format(reason=wz_error_text(self._wz_error)))
            self._wz_chips.setStyleSheet(
                f"color: {ThemeManager.instance().color('accent_red')}; font-weight: bold;")
            self._wz_chips.setToolTip(tr(K.campaign_filter.wz_locked_tip))
            return
        self._wz_chips.setStyleSheet("")
        if not self._wz_codes:
            self._wz_chips.setText(tr(K.campaign_filter.wz_all))
            self._wz_chips.setToolTip("")
            return
        match_key = (
            K.campaign_filter.wz_match_any
            if self._wz_match == MATCH_ANY
            else K.campaign_filter.wz_match_primary
        )
        self._wz_chips.setText(" · ".join(self._wz_codes) + f"  ({tr(match_key)})")
        titles = []
        for code in self._wz_codes:
            node = wz_taxonomy.get_node(code)
            titles.append(f"{code}  {node.title if node else ''}")
        self._wz_chips.setToolTip(
            tr(K.campaign_filter.wz_locked_tip)
            + "\n\n" + "\n".join(titles)
        )

    def set_lead_mode(self, mode: str) -> None:
        """Follow the active profile's lead mode.

        Nothing here is disabled: there is no website control to grey out. The
        mode changes what the base rule requires, so the count is recomputed,
        and it puts a visible line above the filters — otherwise the number of
        companies would jump on a profile switch with nothing to explain it.

        Args:
            mode: A value from :mod:`shared.lead_mode`.
        """
        self._lead_mode = mode
        email_only = is_email_only(mode)
        self._mode_label.setVisible(email_only)
        self._mode_label.setText(tr(K.campaign_filter.mode_email_only))
        self._require_ceo.setToolTip(tr(K.campaign_filter.require_ceo_email_only_tip) if email_only else "")
        # Not _on_any_changed(): the mode is not a filter edit and must not be
        # written into this profile's saved filter state.
        self._update_counts()

    def get_filters(self) -> dict:
        """Return the current filter values as a plain dict.

        Returns:
            Dict with keys:
                require_ceo (bool),
                require_website (bool): from the profile's lead mode, not from
                    a control here. Load reads this dict, so leaving it out
                    would hand the engine a different rule set than the one
                    the count on screen was computed with.
                exclude_contacted_months (int | None):
                    None  = no filter; 0 = only new; N = re-allow after N months.
                    Checks this profile only.
                exclude_contacted_any_months (int | None):
                    Same semantics, but checks ALL profiles (cross-profile).
                filter_countries (list[str])       — clean ISO codes, empty = any,
                filter_plz_list (list[str])        — PLZ codes/patterns (``*``→``_``, ``%`` kept),
                filter_city_tags (list[str])       — LIKE patterns, empty = any,
                filter_industry_tags (list[str])   — LIKE patterns, empty = any.
        """
        valid_plz = _parse_plz(self._plz.text())
        raw_country_tags = self._countries.get_tags()
        filter_countries = [t.strip("%").upper() for t in raw_country_tags if t.strip("%")]

        if self._skip_this_chk.isChecked():
            exclude_contacted_months: int | None = self._skip_this_spin.value()
        else:
            exclude_contacted_months = None

        if self._skip_any_chk.isChecked():
            exclude_contacted_any_months: int | None = self._skip_any_spin.value()
        else:
            exclude_contacted_any_months = None

        return {
            "require_ceo":                      self._require_ceo.isChecked(),
            "require_website":                  requires_website(self._lead_mode),
            "exclude_contacted_months":         exclude_contacted_months,
            "exclude_contacted_any_months":     exclude_contacted_any_months,
            "filter_countries":                 filter_countries,
            "filter_plz_list":                  valid_plz,
            "filter_city_tags":                 self._city.get_tags(),
            "filter_industry_tags":                 self._industry.get_tags(),
            "filter_industry_exclude_tags":         self._industry_exclude.get_tags(),
            "filter_source_tags":                   self._source.get_tags(),
            "dedup":                                self.get_dedup(),
            "manual_excluded_ids":                  self._manual_excluded_ids,
            # Owned by the profile (WZ tab); never part of get_state().
            "filter_wz_codes":                      list(self._wz_codes),
            "wz_match":                             self._wz_match,
            "wz_invalid":                           bool(self._wz_error),
        }

    def set_manual_excluded_ids(self, ids: "frozenset[int] | set[int]") -> None:
        """Apply the IDs confirmed in the name-group review dialog.

        Args:
            ids: Company IDs to skip; empty clears the manual exclusion.
        """
        self._manual_excluded_ids = frozenset(ids)
        self._update_counts()
        self.filters_changed.emit()

    def get_manual_excluded_ids(self) -> frozenset[int]:
        """Return the IDs currently excluded by hand."""
        return self._manual_excluded_ids

    def set_filters(self, filters: dict) -> None:
        """Populate the widget from a dict (inverse of get_filters).

        Args:
            filters: Dict with the same keys as returned by get_filters().
        """
        self._require_ceo.setChecked(filters.get("require_ceo", True))

        ecm = filters.get("exclude_contacted_months")
        if ecm is None:
            self._skip_this_chk.setChecked(False)
            self._skip_this_spin.setValue(0)
        else:
            self._skip_this_chk.setChecked(True)
            self._skip_this_spin.setValue(int(ecm))
        self._skip_this_spin.setEnabled(self._skip_this_chk.isChecked())

        ecam = filters.get("exclude_contacted_any_months")
        if ecam is None:
            self._skip_any_chk.setChecked(False)
            self._skip_any_spin.setValue(0)
        else:
            self._skip_any_chk.setChecked(True)
            self._skip_any_spin.setValue(int(ecam))
        self._skip_any_spin.setEnabled(self._skip_any_chk.isChecked())

        countries = filters.get("filter_countries", [])
        self._countries.set_tags(countries)

        self._plz.setText(", ".join(filters.get("filter_plz_list", [])))
        self._city.set_tags(filters.get("filter_city_tags", []))
        self._industry.set_tags(filters.get("filter_industry_tags", []))
        self._industry_exclude.set_tags(filters.get("filter_industry_exclude_tags", []))
        self._source.set_tags(filters.get("filter_source_tags", []))

    def get_state(self) -> dict:
        """Return serialisable state dict for persistence across sessions.

        The profile's WZ industries are not part of it: they belong to the
        profile and are locked in by :meth:`set_locked_wz` on every load.

        Returns:
            Plain dict suitable for JSON serialisation.
        """
        return {
            "country_tags":          self._countries.get_tags(),
            "plz":                   self._plz.text(),
            # The tick itself is derived from the field, so it needs no key —
            # this is the list to come back to when the preset is switched off.
            "plz_manual":            self._plz_manual,
            "city_tags":             self._city.get_tags(),
            "industry_tags":         self._industry.get_tags(),
            "industry_exclude_tags": self._industry_exclude.get_tags(),
            "source_tags":           self._source.get_tags(),
            "require_ceo":           self._require_ceo.isChecked(),
            "skip_this":             self._skip_this_chk.isChecked(),
            "skip_this_months":      self._skip_this_spin.value(),
            "skip_any":              self._skip_any_chk.isChecked(),
            "skip_any_months":       self._skip_any_spin.value(),
            "dedup":                 self.get_dedup().to_dict(),
        }

    def set_state(self, state: dict) -> None:
        """Restore widget from a previously saved state dict.

        Signals are blocked for the whole duration so that intermediate tag
        changes during restore do not fire _on_filter_changed and accidentally
        persist partial state to the wrong profile key.

        Args:
            state: Dict as returned by get_state().  Missing keys are ignored.
        """
        if not state:
            return
        self.blockSignals(True)
        try:
            self._countries.set_tags(state.get("country_tags", []))
            self._plz_manual = state.get("plz_manual", "")
            self._plz.setText(state.get("plz", ""))
            self._city.set_tags(state.get("city_tags", []))
            self._industry.set_tags(state.get("industry_tags", []))
            self._industry_exclude.set_tags(state.get("industry_exclude_tags", []))
            self._source.set_tags(state.get("source_tags", []))
            self._require_ceo.setChecked(state.get("require_ceo", True))

            # Support legacy keys 'skip_recent' / 'months' from older sessions
            skip_this = state.get("skip_this", state.get("skip_recent", True))
            self._skip_this_chk.setChecked(skip_this)
            self._skip_this_spin.setValue(state.get("skip_this_months", state.get("months", 0)))
            self._skip_this_spin.setEnabled(skip_this)

            skip_any = state.get("skip_any", False)
            self._skip_any_chk.setChecked(skip_any)
            self._skip_any_spin.setValue(state.get("skip_any_months", 0))
            self._skip_any_spin.setEnabled(skip_any)

            if "dedup" in state:
                self.set_dedup(DeduplicationSettings.from_dict(state["dedup"]))
        finally:
            self.blockSignals(False)

    def get_dedup(self) -> DeduplicationSettings:
        """Build a DeduplicationSettings from the current widget state.

        Returns:
            DeduplicationSettings with values from the dedup group checkboxes.
        """
        return DeduplicationSettings(
            same_website=self._dedup_website_chk.isChecked(),
            same_organisation=self._dedup_org_chk.isChecked(),
            same_email_months=(
                self._dedup_email_spin.value()
                if self._dedup_email_chk.isChecked() else None
            ),
            same_ceo_months=(
                self._dedup_ceo_spin.value()
                if self._dedup_ceo_chk.isChecked() else None
            ),
            same_phone=self._dedup_phone_chk.isChecked(),
            same_address_weeks=(
                self._dedup_address_spin.value()
                if self._dedup_address_chk.isChecked() else None
            ),
        )

    def set_dedup(self, dedup: DeduplicationSettings) -> None:
        """Populate the dedup group from a DeduplicationSettings object.

        Args:
            dedup: Settings to apply to the dedup checkboxes and spinboxes.
        """
        self._dedup_website_chk.setChecked(dedup.same_website)
        self._dedup_org_chk.setChecked(dedup.same_organisation)

        email_on = dedup.same_email_months is not None
        self._dedup_email_chk.setChecked(email_on)
        if email_on:
            self._dedup_email_spin.setValue(dedup.same_email_months)  # type: ignore[arg-type]
        self._dedup_email_spin.setEnabled(email_on)

        ceo_on = dedup.same_ceo_months is not None
        self._dedup_ceo_chk.setChecked(ceo_on)
        if ceo_on:
            self._dedup_ceo_spin.setValue(dedup.same_ceo_months)  # type: ignore[arg-type]
        self._dedup_ceo_spin.setEnabled(ceo_on)

        self._dedup_phone_chk.setChecked(dedup.same_phone)

        addr_on = dedup.same_address_weeks is not None
        self._dedup_address_chk.setChecked(addr_on)
        if addr_on:
            self._dedup_address_spin.setValue(dedup.same_address_weeks)  # type: ignore[arg-type]
        self._dedup_address_spin.setEnabled(addr_on)

    def reset(self) -> None:
        """Reset all filters to their defaults."""
        self.set_filters({})

    def get_limit(self) -> int:
        """Return the current company limit value from the spinner."""
        return self._limit_spin.value()

    def set_limit_range(self, min_val: int, max_val: int, default: int) -> None:
        """Configure the company limit spinner range and default.

        Args:
            min_val: Minimum selectable value.
            max_val: Maximum selectable value.
            default: Initial value.
        """
        self._limit_spin.setRange(min_val, max_val)
        self._limit_spin.setValue(default)

    def set_loaded_text(self, text: str) -> None:
        """Update the load-status label next to the LOAD button.

        Args:
            text: Status string, e.g. "Loaded: 142" or "No companies found".
        """
        self._loaded_label.setText(text)

    def set_failed_badge(self, count: int) -> None:
        """Show or hide the failed-companies badge next to the loaded label.

        Args:
            count: Number of loaded companies that have a previous failed send.
                   Pass 0 to hide the badge.
        """
        if count > 0:
            self._failed_label.setText(
                tr(K.campaign_filter.failed_badge).format(n=count)
            )
            self._failed_label.setToolTip(
                tr(K.campaign_filter.failed_badge_tip)
            )
            self._failed_label.setVisible(True)
        else:
            self._failed_label.setVisible(False)

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_wz_row(self, outer: QVBoxLayout) -> None:
        """Add the read-only "WZ industries" row with its edit link."""
        col = QVBoxLayout()
        col.setSpacing(2)
        row = QHBoxLayout()
        row.setSpacing(6)
        self._wz_label = QLabel(tr(K.campaign_filter.wz_label))
        row.addWidget(self._wz_label)
        self._wz_chips = QLabel()
        self._wz_chips.setWordWrap(True)
        self._wz_chips.setSizePolicy(QSizePolicy.Policy.Expanding,
                                     QSizePolicy.Policy.Preferred)
        row.addWidget(self._wz_chips, 1)
        self._wz_edit_btn = QPushButton(tr(K.campaign_filter.wz_edit))
        self._wz_edit_btn.setFlat(True)
        self._wz_edit_btn.clicked.connect(self.wz_edit_requested)
        row.addWidget(self._wz_edit_btn)
        col.addLayout(row)
        self._wz_count = QLabel("")
        self._wz_count.setStyleSheet("font-size: 11px; color: #888;")
        col.addWidget(self._wz_count)
        outer.addLayout(col)
        for widget in (self._wz_label, self._wz_chips, self._wz_edit_btn, self._wz_count):
            widget.setVisible(self._show_wz)
        self._render_wz_row()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 4, 8, 8)
        outer.setSpacing(6)

        # ── Row 1: Country tags ───────────────────────────────────────
        country_col = QVBoxLayout()
        country_col.setSpacing(2)
        self._countries_label = QLabel(tr(K.campaign_filter.countries))
        country_col.addWidget(self._countries_label)
        self._countries = TagInputWidget(
            placeholder=tr(K.campaign_filter.country_ph)
        )
        self._countries.setToolTip(
            tr(K.campaign_filter.countries_tip)
        )
        self._countries.tags_changed.connect(self._on_any_changed)
        country_col.addWidget(self._countries)
        outer.addLayout(country_col)

        # ── Row 2: City + Industry ────────────────────────────────────
        row2 = QHBoxLayout()
        row2.setSpacing(12)

        city_col = QVBoxLayout()
        city_col.setSpacing(2)
        self._city_label = QLabel(tr(K.campaign_filter.city))
        city_col.addWidget(self._city_label)
        self._city = TagInputWidget(
            placeholder=tr(K.campaign_filter.city_ph)
        )
        self._city.setMinimumWidth(150)
        self._city.tags_changed.connect(self._on_any_changed)
        city_col.addWidget(self._city)
        row2.addLayout(city_col)

        industry_col = QVBoxLayout()
        industry_col.setSpacing(2)
        self._industry_label = QLabel(tr(K.campaign_filter.industry))
        industry_col.addWidget(self._industry_label)
        self._industry = TagInputWidget(
            placeholder=tr(K.campaign_filter.industry_ph)
        )
        self._industry.setMinimumWidth(150)
        self._industry.tags_changed.connect(self._on_any_changed)
        industry_col.addWidget(self._industry)
        row2.addLayout(industry_col)

        row2.addStretch()
        outer.addLayout(row2)

        # ── Row 2b: Industry exclude ──────────────────────────────────
        industry_excl_col = QVBoxLayout()
        industry_excl_col.setSpacing(2)
        self._industry_exclude_label = QLabel(
            tr(K.campaign_filter.industry_exclude)
        )
        industry_excl_col.addWidget(self._industry_exclude_label)
        self._industry_exclude = TagInputWidget(
            placeholder=tr(K.campaign_filter.industry_exclude_ph)
        )
        self._industry_exclude.setToolTip(
            tr(K.campaign_filter.industry_exclude_tip)
        )
        self._industry_exclude.tags_changed.connect(self._on_any_changed)
        industry_excl_col.addWidget(self._industry_exclude)
        self._industry_exclude_count = QLabel("")
        self._industry_exclude_count.setStyleSheet("font-size: 11px; color: #888;")
        industry_excl_col.addWidget(self._industry_exclude_count)
        outer.addLayout(industry_excl_col)

        # ── Row 2b2: WZ 2025 target industries (read-only, per profile) ─
        self._build_wz_row(outer)

        # ── Row 2c: Source ─────────────────────────────────────────────
        row_source = QHBoxLayout()
        row_source.setSpacing(12)

        source_col = QVBoxLayout()
        source_col.setSpacing(2)
        self._source_label = QLabel(
            tr(K.campaign_filter.source)
        )
        source_col.addWidget(self._source_label)
        self._source = TagInputWidget(
            placeholder=tr(K.campaign_filter.source_ph)
        )
        self._source.setMinimumWidth(150)
        self._source.setToolTip(
            tr(K.campaign_filter.source_tip)
        )
        self._source.tags_changed.connect(self._on_any_changed)
        source_col.addWidget(self._source)
        row_source.addLayout(source_col)

        row_source.addStretch()
        outer.addLayout(row_source)

        # ── Row 3: PLZ list ───────────────────────────────────────────
        plz_col = QVBoxLayout()
        plz_col.setSpacing(2)
        self._plz_label = QLabel(tr(K.campaign_filter.plz_list))
        plz_col.addWidget(self._plz_label)

        self._plz = QLineEdit()
        self._plz.setPlaceholderText(
            tr(K.campaign_filter.plz_ph)
        )
        self._plz.setToolTip(
            tr(K.campaign_filter.plz_list_tip)
        )
        self._plz.textChanged.connect(self._on_plz_changed)
        plz_col.addWidget(self._plz)

        self._plz_foerder = QCheckBox(self._foerder_label())
        self._plz_foerder.setToolTip(self._foerder_tip())
        self._plz_foerder.toggled.connect(self._on_plz_foerder_toggled)
        plz_col.addWidget(self._plz_foerder)

        # Debounce timer: recompute fires only after user pauses AND all codes are valid.
        self._plz_timer = QTimer(self)
        self._plz_timer.setSingleShot(True)
        self._plz_timer.setInterval(700)
        self._plz_timer.timeout.connect(self._on_any_changed)

        self._plz_info = QLabel()
        self._plz_info.setStyleSheet("font-size: 11px; color: #888;")
        plz_col.addWidget(self._plz_info)
        outer.addLayout(plz_col)

        # ── Filters group (CEO + skip-contacted + dedup) ──────────────
        self._filters_box = QGroupBox(tr(K.campaign_filter.filters_group))
        self._filters_box.setStyleSheet("QGroupBox { font-size: 11px; color: #bbb; }")
        filters_layout = QVBoxLayout(self._filters_box)
        filters_layout.setContentsMargins(6, 6, 6, 6)
        filters_layout.setSpacing(4)

        # Lead-mode banner — hidden in the default mode, so the box looks
        # exactly as before unless the profile actually relaxed a rule.
        self._mode_label = QLabel("")
        self._mode_label.setWordWrap(True)
        self._mode_label.setStyleSheet(
            "font-size: 11px; font-weight: bold; color: "
            f"{ThemeManager.instance().color('warning_text')};"
        )
        self._mode_label.setVisible(False)
        filters_layout.addWidget(self._mode_label)

        # Helper: build a row with checkbox + optional spinbox + optional unit label + count
        def _filter_row(
            chk_attr: str,
            spin_attr: str | None,
            count_attr: str | None,
            label: str,
            unit: str = "",
            extra_label: str = "",
            spin_range: tuple[int, int] = (0, 24),
            default_checked: bool = False,
            spin_default: int = 0,
            connect_chk_changed: bool = True,
            unit_label_attr: str | None = None,
            extra_label_attr: str | None = None,
        ) -> QHBoxLayout:
            row = QHBoxLayout()
            row.setSpacing(6)
            chk = QCheckBox(label)
            chk.setStyleSheet("font-size: 11px;")
            chk.setChecked(default_checked)
            setattr(self, chk_attr, chk)
            row.addWidget(chk)

            if spin_attr is not None:
                spin = NoScrollSpinBox()
                spin.setRange(*spin_range)
                spin.setValue(spin_default)
                spin.setFixedWidth(55)
                spin.setEnabled(default_checked)
                spin.setStyleSheet("font-size: 11px;")
                setattr(self, spin_attr, spin)
                chk.stateChanged.connect(
                    lambda state, s=spin: s.setEnabled(bool(state))
                )
                if connect_chk_changed:
                    chk.stateChanged.connect(self._on_any_changed)
                spin.valueChanged.connect(self._on_any_changed)
                row.addWidget(spin)
                if unit:
                    unit_lbl = QLabel(unit)
                    unit_lbl.setStyleSheet("font-size: 11px; color: #aaa;")
                    if unit_label_attr:
                        setattr(self, unit_label_attr, unit_lbl)
                    row.addWidget(unit_lbl)
            else:
                if connect_chk_changed:
                    chk.stateChanged.connect(self._on_any_changed)

            if extra_label:
                el = QLabel(extra_label)
                el.setStyleSheet("font-size: 11px; color: #888;")
                if extra_label_attr:
                    setattr(self, extra_label_attr, el)
                row.addWidget(el)

            row.addStretch()

            if count_attr is not None:
                count_lbl = QLabel("")
                count_lbl.setStyleSheet("font-size: 11px; color: #888; min-width: 90px;")
                setattr(self, count_attr, count_lbl)
                row.addWidget(count_lbl)

            return row

        # CEO requirement row (with count label)
        require_ceo_row = QHBoxLayout()
        require_ceo_row.setSpacing(6)
        self._require_ceo = QCheckBox(
            tr(K.campaign_filter.require_ceo)
        )
        self._require_ceo.setChecked(True)
        self._require_ceo.setStyleSheet("font-size: 11px;")
        self._require_ceo.stateChanged.connect(self._on_any_changed)
        require_ceo_row.addWidget(self._require_ceo)
        require_ceo_row.addStretch()
        self._require_ceo_count = QLabel("")
        self._require_ceo_count.setStyleSheet("font-size: 11px; color: #888; min-width: 90px;")
        require_ceo_row.addWidget(self._require_ceo_count)
        filters_layout.addLayout(require_ceo_row)

        # Separator between CEO and skip-contacted rows
        sep_ceo = QFrame()
        sep_ceo.setFrameShape(QFrame.Shape.HLine)
        sep_ceo.setStyleSheet(
            f"color: {ThemeManager.instance().color('border')};"
        )
        filters_layout.addWidget(sep_ceo)

        # Skip contacted — this profile only (mutually exclusive with skip_any).
        # connect_chk_changed=False: mutual-exclusion handlers call _on_any_changed
        # themselves after resolving state, avoiding stale-state count updates.
        skip_this_row = _filter_row(
            "_skip_this_chk", "_skip_this_spin", "_skip_this_count",
            tr(K.campaign_filter.skip_this_profile),
            unit=tr(K.campaign_filter.months_unit),
            spin_range=(0, 24),
            default_checked=True,
            spin_default=0,
            connect_chk_changed=False,
            unit_label_attr="_skip_this_unit_lbl",
        )
        filters_layout.addLayout(skip_this_row)

        # Skip contacted — any profile / all companies (mutually exclusive with skip_this)
        skip_any_row = _filter_row(
            "_skip_any_chk", "_skip_any_spin", "_skip_any_count",
            tr(K.campaign_filter.skip_any_profile),
            unit=tr(K.campaign_filter.months_unit),
            spin_range=(0, 24),
            default_checked=False,
            spin_default=0,
            connect_chk_changed=False,
            unit_label_attr="_skip_any_unit_lbl",
        )
        filters_layout.addLayout(skip_any_row)

        # Mutual exclusion: checking one unchecks the other
        self._skip_this_chk.stateChanged.connect(self._on_skip_this_toggled)
        self._skip_any_chk.stateChanged.connect(self._on_skip_any_toggled)

        # Separator between skip-contacted and dedup rows
        sep_dedup = QFrame()
        sep_dedup.setFrameShape(QFrame.Shape.HLine)
        sep_dedup.setStyleSheet(
            f"color: {ThemeManager.instance().color('border')};"
        )
        filters_layout.addWidget(sep_dedup)

        # Dedup rows
        filters_layout.addLayout(_filter_row(
            "_dedup_website_chk", None, "_dedup_website_count",
            tr(K.campaign_filter.dedup_website),
            default_checked=True,
        ))
        filters_layout.addLayout(_filter_row(
            "_dedup_org_chk", None, "_dedup_org_count",
            tr(K.campaign_filter.dedup_organisation),
            default_checked=True,
        ))
        filters_layout.addLayout(_filter_row(
            "_dedup_email_chk", "_dedup_email_spin", "_dedup_email_count",
            tr(K.campaign_filter.dedup_email),
            unit=tr(K.campaign_filter.dedup_months),
            spin_range=(0, 24),
            unit_label_attr="_dedup_email_unit_lbl",
        ))
        filters_layout.addLayout(_filter_row(
            "_dedup_ceo_chk", "_dedup_ceo_spin", "_dedup_ceo_count",
            tr(K.campaign_filter.dedup_ceo),
            unit=tr(K.campaign_filter.dedup_months),
            extra_label=tr(K.campaign_filter.dedup_this_profile),
            spin_range=(0, 24),
            unit_label_attr="_dedup_ceo_unit_lbl",
            extra_label_attr="_dedup_ceo_extra_lbl",
        ))
        filters_layout.addLayout(_filter_row(
            "_dedup_phone_chk", None, "_dedup_phone_count",
            tr(K.campaign_filter.dedup_phone),
        ))
        filters_layout.addLayout(_filter_row(
            "_dedup_address_chk", "_dedup_address_spin", "_dedup_address_count",
            tr(K.campaign_filter.dedup_address),
            unit=tr(K.campaign_filter.dedup_weeks),
            spin_range=(0, 52),
            unit_label_attr="_dedup_address_unit_lbl",
        ))

        # Manual name-group review. Not a filter row: the "first N words match"
        # key behind it is too coarse to apply without the user seeing the
        # groups first (see ui/dialogs/org_group_preview_dialog.py).
        review_row = QHBoxLayout()
        self._review_groups_btn = QPushButton(
            tr(K.campaign_filter.review_groups)
        )
        self._review_groups_btn.clicked.connect(self.review_groups_requested.emit)
        review_row.addWidget(self._review_groups_btn)
        self._manual_excluded_count = QLabel("")
        review_row.addWidget(self._manual_excluded_count)
        review_row.addStretch()
        filters_layout.addLayout(review_row)

        # Company count label (right-aligned inside filters box)
        count_row = QHBoxLayout()
        count_row.addStretch()
        sep_v = QFrame()
        sep_v.setFrameShape(QFrame.Shape.VLine)
        sep_v.setStyleSheet("color: #555;")
        count_row.addWidget(sep_v)
        self._count_label = QLabel()
        self._count_label.setStyleSheet(
            "color: #90CAF9; font-size: 11px; font-style: italic;"
        )
        self._count_label.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed
        )
        count_row.addWidget(self._count_label)
        filters_layout.addLayout(count_row)

        outer.addWidget(self._filters_box)

        # ── Load row ──────────────────────────────────────────────────
        load_row = QHBoxLayout()
        load_row.setSpacing(6)

        self._limit_spin = NoScrollSpinBox()
        self._limit_spin.setRange(1, 5000)
        self._limit_spin.setValue(300)
        self._limit_spin.setMinimumWidth(145)
        self._limit_spin.setSuffix(
            f" {tr(K.campaign_filter.companies_suffix)}"
        )
        load_row.addWidget(self._limit_spin)

        self._load_btn = QPushButton(
            f"🔄 {tr(K.campaign_filter.load_btn)}"
        )
        self._load_btn.setStyleSheet(
            "background-color: #2196F3; color: white; font-size: 12px;"
            " padding: 5px 16px; font-weight: bold; border-radius: 3px;"
        )
        self._load_btn.clicked.connect(self._on_load_clicked)
        load_row.addWidget(self._load_btn)

        self._loaded_label = QLabel(tr(K.campaign_filter.not_loaded))
        self._loaded_label.setStyleSheet("font-size: 11px; color: #888;")
        load_row.addWidget(self._loaded_label)

        self._failed_label = QLabel()
        self._failed_label.setStyleSheet(
            "font-size: 11px; color: #FF7043;"
            " background: #2A1200; border-radius: 3px; padding: 1px 6px;"
        )
        self._failed_label.setVisible(False)
        load_row.addWidget(self._failed_label)

        self._refresh_btn = QPushButton(tr(K.campaign_filter.refresh_data))
        self._refresh_btn.setStyleSheet(
            "background-color: #546E7A; color: white; font-size: 11px;"
            " padding: 4px 10px; border-radius: 3px;"
        )
        self._refresh_btn.setToolTip(tr(K.campaign_filter.refresh_data_tip))
        self._refresh_btn.clicked.connect(self.refresh_data_requested)
        load_row.addWidget(self._refresh_btn)

        load_row.addStretch()
        outer.addLayout(load_row)

    # ------------------------------------------------------------------
    # Retranslate (called when UI language changes)
    # ------------------------------------------------------------------

    def retranslate(self) -> None:
        """Update all translatable text to the current language."""
        self.setTitle(tr(K.campaign_filter.title))

        # Re-applies the mode banner, its tooltip and the count suffix.
        self.set_lead_mode(self._lead_mode)

        self._countries_label.setText(tr(K.campaign_filter.countries))
        self._countries.setPlaceholderText(tr(K.campaign_filter.country_ph))
        self._countries.setToolTip(
            tr(K.campaign_filter.countries_tip)
        )

        self._city_label.setText(tr(K.campaign_filter.city))
        self._city.setPlaceholderText(tr(K.campaign_filter.city_ph))

        self._industry_label.setText(tr(K.campaign_filter.industry))
        self._industry.setPlaceholderText(tr(K.campaign_filter.industry_ph))

        self._industry_exclude_label.setText(
            tr(K.campaign_filter.industry_exclude)
        )
        self._industry_exclude.setPlaceholderText(
            tr(K.campaign_filter.industry_exclude_ph)
        )
        self._industry_exclude.setToolTip(
            tr(K.campaign_filter.industry_exclude_tip)
        )

        self._source_label.setText(
            tr(K.campaign_filter.source)
        )
        self._source.setPlaceholderText(
            tr(K.campaign_filter.source_ph)
        )
        self._source.setToolTip(
            tr(K.campaign_filter.source_tip)
        )

        self._wz_label.setText(tr(K.campaign_filter.wz_label))
        self._wz_edit_btn.setText(tr(K.campaign_filter.wz_edit))
        self._render_wz_row()

        self._plz_label.setText(tr(K.campaign_filter.plz_list))
        self._plz.setPlaceholderText(tr(K.campaign_filter.plz_ph))
        self._plz.setToolTip(
            tr(K.campaign_filter.plz_list_tip)
        )

        self._plz_foerder.setText(self._foerder_label())
        self._plz_foerder.setToolTip(self._foerder_tip())

        self._filters_box.setTitle(tr(K.campaign_filter.filters_group))

        self._require_ceo.setText(
            tr(K.campaign_filter.require_ceo)
        )
        self._require_ceo.setToolTip(
            tr(K.campaign_filter.require_ceo_tip)
        )

        months = tr(K.campaign_filter.months_unit)
        skip_this_text = tr(K.campaign_filter.skip_this_profile)
        if self._profile_display_name:
            skip_this_text += f" ({self._profile_display_name})"
        self._skip_this_chk.setText(skip_this_text)
        if hasattr(self, '_skip_this_unit_lbl'):
            self._skip_this_unit_lbl.setText(months)

        self._skip_any_chk.setText(
            tr(K.campaign_filter.skip_any_profile)
        )
        if hasattr(self, '_skip_any_unit_lbl'):
            self._skip_any_unit_lbl.setText(months)

        self._dedup_website_chk.setText(
            tr(K.campaign_filter.dedup_website)
        )
        self._dedup_org_chk.setText(
            tr(K.campaign_filter.dedup_organisation)
        )
        self._dedup_email_chk.setText(
            tr(K.campaign_filter.dedup_email)
        )
        if hasattr(self, '_dedup_email_unit_lbl'):
            self._dedup_email_unit_lbl.setText(months)

        self._dedup_ceo_chk.setText(
            tr(K.campaign_filter.dedup_ceo)
        )
        if hasattr(self, '_dedup_ceo_unit_lbl'):
            self._dedup_ceo_unit_lbl.setText(months)
        if hasattr(self, '_dedup_ceo_extra_lbl'):
            self._dedup_ceo_extra_lbl.setText(
                tr(K.campaign_filter.dedup_this_profile)
            )

        self._dedup_phone_chk.setText(
            tr(K.campaign_filter.dedup_phone)
        )
        self._dedup_address_chk.setText(
            tr(K.campaign_filter.dedup_address)
        )
        self._review_groups_btn.setText(
            tr(K.campaign_filter.review_groups)
        )
        if hasattr(self, '_dedup_address_unit_lbl'):
            self._dedup_address_unit_lbl.setText(
                tr(K.campaign_filter.dedup_weeks)
            )

        self._limit_spin.setSuffix(
            f" {tr(K.campaign_filter.companies_suffix)}"
        )
        self._load_btn.setText(f"🔄 {tr(K.campaign_filter.load_btn)}")
        self._refresh_btn.setText(tr(K.campaign_filter.refresh_data))
        self._refresh_btn.setToolTip(tr(K.campaign_filter.refresh_data_tip))

    # ------------------------------------------------------------------
    # Internal slots
    # ------------------------------------------------------------------

    def _on_load_clicked(self) -> None:
        """Emit load_requested with current limit and filters."""
        self.load_requested.emit(self._limit_spin.value(), self.get_filters())

    def _on_skip_this_toggled(self, state: int) -> None:
        """Resolve mutual exclusion with skip_any, then update counts."""
        if state and self._skip_any_chk.isChecked():
            self._skip_any_chk.blockSignals(True)
            self._skip_any_chk.setChecked(False)
            self._skip_any_spin.setEnabled(False)
            self._skip_any_chk.blockSignals(False)
        # Call after mutual exclusion is fully resolved so counts see final state.
        self._on_any_changed()

    def _on_skip_any_toggled(self, state: int) -> None:
        """Resolve mutual exclusion with skip_this, then update counts."""
        if state and self._skip_this_chk.isChecked():
            self._skip_this_chk.blockSignals(True)
            self._skip_this_chk.setChecked(False)
            self._skip_this_spin.setEnabled(False)
            self._skip_this_chk.blockSignals(False)
        # Call after mutual exclusion is fully resolved so counts see final state.
        self._on_any_changed()

    def _on_any_changed(self) -> None:
        """Emit filters_changed and refresh count labels synchronously."""
        self.filters_changed.emit()
        self._update_counts()

    @staticmethod
    def _foerder_label() -> str:
        """Return the preset checkbox label, carrying the code count."""
        return tr(K.campaign_filter.plz_foerder).format(n=len(FOERDER_PLZ_80))

    @staticmethod
    def _foerder_tip() -> str:
        """Return the preset checkbox tooltip."""
        return tr(K.campaign_filter.plz_foerder_tip)

    def _on_plz_foerder_toggled(self, checked: bool) -> None:
        """[Checkbox: 80 % subsidy area] Fill the PLZ list, or put back what was there.

        The codes go into the field itself rather than into a separate flag:
        the campaign then runs on exactly what the user can see, the list stays
        editable, and every path that already reads the field — the count
        label, the filter engine, the saved filter state — needs no knowledge
        of the preset at all.

        Args:
            checked: New checkbox state.
        """
        if checked:
            self._plz_manual = self._plz.text()
            self._plz.setText(_FOERDER_PLZ_TEXT)
        else:
            self._plz.setText(self._plz_manual)

    def _sync_foerder_checkbox(self) -> None:
        """Make the checkbox agree with the field, without firing its handler.

        Ticked means "this is the subsidy area, all of it". Deleting one code
        makes that false, so the box goes off — it must never claim a filter
        the field does not hold.
        """
        self._plz_foerder.blockSignals(True)
        self._plz_foerder.setChecked(self._plz.text().strip() == _FOERDER_PLZ_TEXT)
        self._plz_foerder.blockSignals(False)

    def _on_plz_changed(self) -> None:
        """Update the entry count label and schedule a debounced recompute.

        The label updates immediately on every keystroke.  The filter engine
        recompute is deferred by 500 ms so rapid typing does not trigger a
        full ``engine.recompute_all`` on each character.  Postal code format
        is not validated here — any non-empty string is accepted, which
        covers DE (10115), AT/CH (1010), NL (1234 AB), GB (SW1A 2AA), etc.
        """
        self._sync_foerder_checkbox()
        entries = _parse_plz(self._plz.text())
        if entries:
            self._plz_info.setText(f"{len(entries)} PLZ")
            self._plz_info.setStyleSheet("font-size: 11px; color: #888;")
        else:
            self._plz_info.setText("")
        self._plz.setStyleSheet("")
        self._plz_timer.start()  # (re)starts 500 ms debounce

    def _update_counts(self) -> None:
        """Recompute filter rules and update all count labels synchronously.

        No-op if no engine is attached or engine has no data loaded.
        """
        engine = self._engine
        if engine is None or not engine.is_loaded:
            self._count_label.setText("")
            return

        params = EngineParams.from_filter_widget(
            self.get_filters(),
            campaign_type=self._campaign_type,
            profile_id=self._profile_name or '',
        )
        locked: frozenset[int] = frozenset()
        if self._held_ids_provider is not None:
            try:
                reserved, locked = self._held_ids_provider()
                params.reserved_ids = frozenset(reserved)
            except Exception as exc:
                # A count that is a few too high beats no count at all; Load
                # reads the held IDs itself and fails loudly if it cannot.
                locked = frozenset()
                logger.warning(f"Could not read held company IDs for the count: {exc}")
        engine.recompute_all(params)

        # Update PLZ info label with real unique-PLZ count when wildcards are present.
        plz_list = params.filter_plz_list
        if plz_list and any("_" in p or "%" in p for p in plz_list):
            real_count = engine.count_matching_plz(plz_list)
            self._plz_info.setText(f"{real_count} PLZ")
            self._plz_info.setStyleSheet("font-size: 11px; color: #888;")

        # Locked IDs come off after the rules, as in the load path, so a
        # running campaign's companies do not hand their place to duplicates.
        locked_n = engine.count_included(locked) if locked else 0
        total = engine.count() - locked_n
        db_total = engine.total_companies
        text = (
            tr(K.campaign_filter.company_count).format(count=total)
            + (f" / {db_total:,}" if db_total else "")
        )
        # Say where the held companies went — otherwise a scheduled campaign
        # makes the count drop with no visible filter to explain it.
        held = engine.marginal('reserved_ids') + locked_n
        if held:
            text += " · " + tr(K.campaign_filter.held_excluded).format(n=held)
        # Same reasoning as the held-companies clause: a count that grew
        # because the profile stopped requiring a website should say so.
        if is_email_only(self._lead_mode):
            text += " · " + tr(K.campaign_filter.count_no_website_needed)
        self._count_label.setText(text)

        # Debug breakdown: base rule + optional rules
        base_rule = 'base_email' if self._campaign_type == 'email' else 'base_forms'
        logger.debug(
            "Filter breakdown: %d db → base=%s, ceo=%s, website=%s, result=%d",
            db_total,
            engine.raw_excluded(base_rule),
            engine.raw_excluded('require_ceo'),
            engine.raw_excluded('same_website'),
            total,
        )

        # Show marginal per-rule exclusion count: how many companies this rule
        # exclusively excludes ABOVE what all other active rules already exclude.
        # This gives context-aware numbers — e.g. with industry='test' (8 companies),
        # require_ceo shows how many of *those 8* lack a CEO, not the full-DB total.
        # None from raw_excluded = rule inactive → hide label.
        tmpl = tr(K.campaign_filter.dedup_excluded)
        _all_labels: dict[str, QLabel] = {
            "require_ceo":      self._require_ceo_count,
            "skip_this":        self._skip_this_count,
            "skip_any":         self._skip_any_count,
            "industry_exclude": self._industry_exclude_count,
            "same_website":     self._dedup_website_count,
            "same_organisation": self._dedup_org_count,
            "manual_excluded":  self._manual_excluded_count,
            "same_email":       self._dedup_email_count,
            "same_ceo":         self._dedup_ceo_count,
            "same_phone":       self._dedup_phone_count,
            "same_address":     self._dedup_address_count,
        }
        for rule_name, count_lbl in _all_labels.items():
            if engine.raw_excluded(rule_name) is None:  # rule inactive
                count_lbl.setText("")
            else:
                n = engine.marginal(rule_name)
                count_lbl.setText(tmpl.format(n=n))
        self._update_wz_count(engine)

    def _update_wz_count(self, engine: FilterEngine) -> None:
        """Say how many companies the WZ restriction removes, and why."""
        split = engine.wz_marginal()
        if split is None:
            self._wz_count.setText("")
        elif self._wz_error:
            self._wz_count.setText(tr(K.campaign_filter.wz_invalid_count).format(n=split[0]))
        elif not engine.has_wz:
            self._wz_count.setText(tr(K.campaign_filter.wz_loading))
        else:
            excluded, pending = split
            self._wz_count.setText(tr(K.campaign_filter.wz_excluded).format(n=excluded, m=pending))
