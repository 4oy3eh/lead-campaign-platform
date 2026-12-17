#!/usr/bin/env python3
"""
Email Campaign tab — load companies, configure campaign settings, launch.

Every run goes through the scheduler, so it is tracked in the Scheduled tab and
its followups fire off a real campaign record.  When it runs is the first thing
Step 2 asks: *Now* opens the window at the current minute and closes it at
midnight, *Scheduled* reveals a date and a time window.

The letter dates are derived from that send date, not from today, and a date the
user picks by hand is never silently recomputed — see :meth:`_re_derive_letter_dates`.
Such a date is also stored (``letter_date_pins``), because the day offsets alone
cannot express it: derived from today, they walk forward one day per calendar
day, so a date entered yesterday came back a day later this morning.
Pause/Resume/Stop controls live exclusively in CampaignManagerTab.
"""

from datetime import datetime, timedelta, date

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QGroupBox, QFormLayout, QComboBox, QButtonGroup, QRadioButton,
    QCheckBox, QTimeEdit, QSizePolicy, QScrollArea, QProgressBar, QDateEdit,
)
from ui.widgets.no_scroll_spinbox import NoScrollSpinBox
from PyQt6.QtCore import pyqtSignal, QTime, Qt, QDate
import logging

from shared.i18n import get_i18n
from shared.i18n_keys import K
from shared.lead_mode import allows_contact_forms, allows_ki_text
from ui.widgets.campaign_filter_widget import CampaignFilterWidget
from ui.widgets.settings_group import save_settings
from ui.theme import ThemeManager

logger = logging.getLogger(__name__)

# Letter-date offsets the spinboxes accept.  0 dates the letter on the day the
# campaign goes out; a negative offset dates it after that day.  The customer
# asked for both, so no direction is refused.
_MIN_DAYS_BEFORE = -999
_MAX_DAYS_BEFORE = 999

# An instant run has no end the user chose, so it works through its list and
# stops when the list is done; the window is simply left open until midnight.
_INSTANT_WINDOW_END = "23:59"

# What one mail takes with no delay at all, for the duration estimate. Measured
# from the app log and a timed SES round trip; with KI-Text the page fetch and
# the Gemini answer dominate, and the loop waits for them whatever the delay is.
_SECONDS_PER_MAIL_KI = 6
_SECONDS_PER_MAIL_PLAIN = 1

# Below this the delay no longer sets the pace of a KI campaign, so say so.
_LOW_DELAY_HINT_BELOW = 10


def derive_letter_date(send_date: date, days_before: int) -> date:
    """Return the letter date that lies *days_before* days before the send date.

    Args:
        send_date: Day the campaign will actually go out.
        days_before: Offset in days, as shown in the spinbox.

    Returns:
        The resulting letter date.
    """
    return send_date - timedelta(days=days_before)


def derive_days_before(send_date: date, letter_date: date) -> int:
    """Return the spinbox offset matching a hand-picked letter date.

    Args:
        send_date: Day the campaign will actually go out.
        letter_date: Date the user picked for the letter.

    Returns:
        Offset in days, clamped to the spinbox range.
    """
    return max(_MIN_DAYS_BEFORE, min(_MAX_DAYS_BEFORE, (send_date - letter_date).days))


def usable_pin(raw) -> date | None:
    """Return a stored hand-picked letter date, if there is a readable one.

    A letter date the user typed is an answer to "which day did that letter
    carry?", so it has to survive a restart. Any day is accepted, including
    the send day and days after it.

    Args:
        raw: Stored value, ISO ``YYYY-MM-DD``, or None/empty for "no pin".

    Returns:
        The pinned date, or None when there is none or it is unreadable.
    """
    if not raw:
        return None
    if isinstance(raw, date):
        pinned = raw
    else:
        try:
            pinned = date.fromisoformat(str(raw).strip())
        except ValueError:
            logger.warning(f"Ignoring unreadable letter date pin: {raw!r}")
            return None
    return pinned


class SendingTab(QWidget):
    """Email campaign tab: load companies, configure settings, schedule campaign.

    Pause/Resume/Stop are handled in CampaignManagerTab (Active tab).
    """

    preview_requested   = pyqtSignal()   # open CampaignPreviewDialog
    launch_requested    = pyqtSignal(bool)  # True = start now, False = scheduled
    load_requested      = pyqtSignal(int, dict)  # (company limit, filters)
    settings_saved      = pyqtSignal(dict)

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.i18n = get_i18n()
        self._profile_id: str | None = None
        # Companies currently loaded, for the run-length estimate.
        self._loaded_count: int = 0
        # False in e-mail-only mode, where no KI-Text is ever generated.
        self._ki_possible: bool = True
        # A letter date the user picked by hand stays put when the send date
        # moves; one still derived from its spinbox follows along.
        self._letter_touched: dict[int, bool] = {1: False, 2: False}
        # The user's own contact-forms choice, kept while something forces the
        # checkbox off so lifting that force restores what they picked.
        self._send_forms_user_choice: bool = True
        # Two independent reasons can force the checkbox off. They are stored
        # separately and applied together: writing setEnabled directly from
        # each of them meant the one that lifted last re-enabled the checkbox
        # while the other reason was still standing.
        self._forms_locked_test_mode: bool = False
        self._forms_locked_email_only: bool = False
        self.init_ui()
        # _load_filter_state() is NOT called here — profile_id is not yet known.
        # It is called by set_profile_id() after MainWindow wires the active profile.
        # Restore persisted checkbox state
        self._send_forms_user_choice = config.settings.campaign.send_forms_enabled
        self.send_forms_checkbox.setChecked(self._send_forms_user_choice)
        self.send_forms_checkbox.toggled.connect(self._on_send_forms_toggled)
        # Seed the per-campaign PDF-count from the firm default (mirrored into
        # config.campaign by apply_profile). This is a per-run override; the firm
        # value in profile.json stays the source of truth.
        self._select_pdf_count(config.settings.campaign.pdf_count)
        # Apply date-row visibility for the seeded value (setCurrentIndex may not
        # emit a change signal if the index was already correct).
        self._apply_pdf_count_visibility()
        # Instant is the default, so the date and window rows start hidden.
        self._settings_form.setRowVisible(self._schedule_date_row_idx, False)
        self._settings_form.setRowVisible(self._window_row_idx, False)
        # Nothing loaded yet, so there is nothing to estimate.
        self._settings_form.setRowVisible(self._estimate_row_idx, False)

    # =========================================================================
    # UI BUILD
    # =========================================================================

    def init_ui(self):
        """Build layout: Step 1 (Load) → Step 2 (Settings + Start), scrollable."""
        outer = QVBoxLayout()
        outer.setContentsMargins(0, 0, 0, 0)
        self.setLayout(outer)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        outer.addWidget(scroll)

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setSpacing(8)
        scroll.setWidget(container)

        # ── Step 1: Filter + Load ─────────────────────────────────────────────
        self.step1_group = QGroupBox()
        step1_box = QVBoxLayout()
        self.step1_group.setLayout(step1_box)

        self._filter_widget = CampaignFilterWidget()
        self._filter_widget.load_requested.connect(self.load_requested)
        self._filter_widget.filters_changed.connect(self._on_filter_changed)
        step1_box.addWidget(self._filter_widget)
        layout.addWidget(self.step1_group)

        # ── Step 2: Send settings ─────────────────────────────────────────────
        self.settings_group = QGroupBox()
        form = QFormLayout()
        self.settings_group.setLayout(form)

        campaign = self.config.settings.campaign
        _exp = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._settings_form = form

        # ── When to run ───────────────────────────────────────────────────────
        # First question of Step 2, because it decides the send date every other
        # date on this form is measured against.
        self.mode_now_radio = QRadioButton()
        self.mode_scheduled_radio = QRadioButton()
        self.mode_now_radio.setChecked(True)
        self._mode_group = QButtonGroup(self)
        self._mode_group.addButton(self.mode_now_radio)
        self._mode_group.addButton(self.mode_scheduled_radio)
        self.mode_label = QLabel()
        mode_row = QHBoxLayout()
        mode_row.addWidget(self.mode_now_radio)
        mode_row.addWidget(self.mode_scheduled_radio)
        mode_row.addStretch()
        form.addRow(self.mode_label, mode_row)

        # Scheduled date — only meaningful in scheduled mode
        self.schedule_date_edit = QDateEdit()
        self.schedule_date_edit.setCalendarPopup(True)
        self.schedule_date_edit.setDisplayFormat("dd.MM.yyyy")
        self.schedule_date_edit.setMinimumDate(QDate.currentDate())
        self.schedule_date_edit.setDate(QDate.currentDate())
        self.schedule_date_label = QLabel()
        schedule_date_row = QHBoxLayout()
        schedule_date_row.addWidget(self.schedule_date_edit)
        schedule_date_row.addStretch()
        form.addRow(self.schedule_date_label, schedule_date_row)
        self._schedule_date_row_idx = form.rowCount() - 1

        # Time window — the scheduler starts the run inside it and stops the
        # run at its end; instant runs use now → midnight instead.
        self.window_start_edit = QTimeEdit()
        self.window_start_edit.setDisplayFormat("HH:mm")
        self.window_start_edit.setTime(QTime(9, 0))
        self.window_end_edit = QTimeEdit()
        self.window_end_edit.setDisplayFormat("HH:mm")
        self.window_end_edit.setTime(QTime(17, 0))
        self.window_label = QLabel()
        self.window_dash_label = QLabel("–")
        window_row = QHBoxLayout()
        window_row.addWidget(self.window_start_edit)
        window_row.addWidget(self.window_dash_label)
        window_row.addWidget(self.window_end_edit)
        window_row.addStretch()
        form.addRow(self.window_label, window_row)
        self._window_row_idx = form.rowCount() - 1

        # Delay
        self.delay_spin = NoScrollSpinBox()
        self.delay_spin.setRange(0, 600)
        self.delay_spin.setValue(campaign.delay_between_emails)
        self.delay_label = QLabel()
        self.delay_hint_label = QLabel()
        self.delay_hint_label.setStyleSheet(
            f"color: {ThemeManager.instance().color('accent_orange')}; font-size: 12px;"
        )
        delay_row = QHBoxLayout()
        delay_row.addWidget(self.delay_spin)
        delay_row.addWidget(self.delay_hint_label)
        delay_row.addStretch()
        form.addRow(self.delay_label, delay_row)
        self.delay_spin.valueChanged.connect(self._update_delay_hint)
        self._update_delay_hint()

        # PDF-attachment count (per-campaign override, seeded from firm default).
        # Placed BEFORE the letter dates because it drives their visibility:
        # Kein PDF → no dates needed; Nur PDF 1 → only Brief 1; PDF 1+2 → both.
        # Item data holds the integer count (0/1/2); labels set in retranslate().
        self.pdf_count_combo = QComboBox()
        self.pdf_count_combo.addItem("", 0)
        self.pdf_count_combo.addItem("", 1)
        self.pdf_count_combo.addItem("", 2)
        self.pdf_count_label = QLabel()
        form.addRow(self.pdf_count_label, self.pdf_count_combo)

        # Letter 1: spinbox + date picker (bidirectional sync)
        self.letter1_days_spin = NoScrollSpinBox()
        self.letter1_days_spin.setRange(_MIN_DAYS_BEFORE, _MAX_DAYS_BEFORE)
        self.letter1_days_spin.setMinimumWidth(52)
        self.letter1_days_spin.setValue(campaign.letter_1_days_before)
        self.letter1_date_edit = QDateEdit()
        self.letter1_date_edit.setCalendarPopup(True)
        self.letter1_date_edit.setDisplayFormat("dd.MM.yyyy")
        letter1_row = QHBoxLayout()
        letter1_row.addWidget(self.letter1_days_spin)
        letter1_row.addWidget(self.letter1_date_edit)
        letter1_row.addStretch()
        self.letter1_label = QLabel()
        form.addRow(self.letter1_label, letter1_row)
        self._letter1_row_idx = form.rowCount() - 1

        # Letter 2: spinbox + date picker (bidirectional sync)
        self.letter2_days_spin = NoScrollSpinBox()
        self.letter2_days_spin.setRange(_MIN_DAYS_BEFORE, _MAX_DAYS_BEFORE)
        self.letter2_days_spin.setMinimumWidth(52)
        self.letter2_days_spin.setValue(campaign.letter_2_days_before)
        self.letter2_date_edit = QDateEdit()
        self.letter2_date_edit.setCalendarPopup(True)
        self.letter2_date_edit.setDisplayFormat("dd.MM.yyyy")
        letter2_row = QHBoxLayout()
        letter2_row.addWidget(self.letter2_days_spin)
        letter2_row.addWidget(self.letter2_date_edit)
        letter2_row.addStretch()
        self.letter2_label = QLabel()
        form.addRow(self.letter2_label, letter2_row)
        self._letter2_row_idx = form.rowCount() - 1

        # Initialise date pickers from spinbox values, then wire bidirectional sync
        self._re_derive_letter_dates()
        # …and put back any date the user pinned in an earlier session, which
        # the offsets alone cannot express: they are relative to today, so a
        # date derived from them walks forward one day per calendar day.
        self._restore_letter_date_pins({
            'letter_1_date': campaign.letter_1_date,
            'letter_2_date': campaign.letter_2_date,
        })
        self.letter1_days_spin.valueChanged.connect(lambda v: self._on_letter_days_changed(1, v))
        self.letter1_date_edit.dateChanged.connect(lambda d: self._on_letter_date_changed(1, d))
        self.letter2_days_spin.valueChanged.connect(lambda v: self._on_letter_days_changed(2, v))
        self.letter2_date_edit.dateChanged.connect(lambda d: self._on_letter_date_changed(2, d))

        # Mode and scheduled date both move the send date the letter dates are
        # measured against, so both re-derive them.
        self.mode_now_radio.toggled.connect(self._on_mode_changed)
        self.schedule_date_edit.dateChanged.connect(self._re_derive_letter_dates)

        # Now that both letter-date row indices are known, let the PDF-count
        # selector show/hide them (connected here to avoid firing during the
        # combo's initial addItem calls, before the indices exist).
        self.pdf_count_combo.currentIndexChanged.connect(self._apply_pdf_count_visibility)

        # Estimated finish — an instant run has no end time to show, so say how
        # long it is likely to take instead: time per mail × companies from this
        # minute (see _update_estimate for why that is not just the delay).
        self.estimate_label = QLabel()
        self.estimate_label.setStyleSheet(
            f"color: {ThemeManager.instance().color('accent_orange')}; font-size: 12px;"
        )
        estimate_row = QHBoxLayout()
        estimate_row.addWidget(self.estimate_label)
        estimate_row.addStretch()
        form.addRow("", estimate_row)
        self._estimate_row_idx = form.rowCount() - 1
        self.delay_spin.valueChanged.connect(self._update_estimate)

        # Also send contact forms checkbox
        self.send_forms_checkbox = QCheckBox()
        self.send_forms_checkbox_label = QLabel()
        send_forms_row = QHBoxLayout()
        send_forms_row.addWidget(self.send_forms_checkbox)
        send_forms_row.addWidget(self.send_forms_checkbox_label)
        send_forms_row.addStretch()
        form.addRow(send_forms_row)

        # Save settings button
        self.save_settings_btn = QPushButton()
        self.save_settings_btn.clicked.connect(self._on_save_settings)
        self.save_settings_btn.setStyleSheet(
            f"background-color: {ThemeManager.instance().color('accent_teal')};"
            " color: white; font-size: 12px; padding: 6px;"
        )
        form.addRow(self.save_settings_btn)

        # "running" hint label
        self._running_hint = QLabel()
        self._running_hint.setStyleSheet(
            f"color: {ThemeManager.instance().color('accent_yellow')}; font-size: 12px; font-weight: bold;"
        )
        self._running_hint.setVisible(False)

        # Preview button — shows email 1 + PDF + attachments for one company
        self.preview_btn = QPushButton()
        self.preview_btn.clicked.connect(self.preview_requested.emit)
        self.preview_btn.setSizePolicy(_exp)

        # Launch button — one button for both modes; its label and colour follow
        # the mode radio, so what it will do is never ambiguous.
        self.launch_btn = QPushButton()
        self.launch_btn.clicked.connect(self._on_launch)
        self.launch_btn.setSizePolicy(_exp)

        ThemeManager.instance().theme_changed.connect(self._apply_btn_theme)
        self._apply_btn_theme(ThemeManager.instance().current_theme)

        start_row = QHBoxLayout()
        start_row.addWidget(self.launch_btn)
        start_row.addWidget(self.preview_btn)
        start_row.addWidget(self._running_hint)
        start_row.addStretch()
        form.addRow(start_row)

        # Contact-form progress bar (shown only when send_forms is enabled)
        self._form_progress_bar = QProgressBar()
        self._form_progress_bar.setRange(0, 0)  # indeterminate until we know total
        self._form_progress_bar.setTextVisible(True)
        self._form_progress_bar.setFormat("Forms: 0 ✅  0 ⏭  0 ❌")
        self._form_progress_bar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._form_progress_bar.setStyleSheet(
            f"QProgressBar {{ border: 1px solid {ThemeManager.instance().color('border')};"
            f" border-radius: 4px; font-size: 11px; height: 18px; }}"
            f" QProgressBar::chunk {{ background: #26A69A; border-radius: 3px; }}"
        )
        self._form_progress_bar.setVisible(False)
        form.addRow(self._form_progress_bar)

        layout.addWidget(self.settings_group)
        layout.addStretch()

        self.retranslate()

    # =========================================================================
    # AUTO-STOP TIMER
    # =========================================================================

    def _load_filter_state(self) -> None:
        """Restore filter widget state from config (called once on init and on profile switch)."""
        if self._profile_id is None:
            return
        settings = self.config.settings
        # The legacy global filters serve a profile that never saved its own.
        state = settings.email_filters.get(self._profile_id) or settings.email_filter
        try:
            if state:
                self._filter_widget.set_state(state)
        except Exception as e:
            logger.error(f"Failed to load email filter state: {e}")

    def _on_filter_changed(self) -> None:
        """Persist filter state to config whenever any filter changes."""
        if self._profile_id is None:
            return
        settings = self.config.settings
        settings.email_filters = {
            **settings.email_filters, self._profile_id: self._filter_widget.get_state(),
        }
        save_settings(self, self.config, quiet=True)

    def get_filters(self) -> dict:
        """Return the filter widget's current settings.

        Same dict the ``load_requested`` signal carries. Exposed so callers
        that load companies through another route — the discovery hand-off —
        can re-apply the campaign's safety rules to their own ID list.

        Returns:
            Filter dict from :meth:`CampaignFilterWidget.get_filters`.
        """
        return self._filter_widget.get_filters()

    def set_profile_id(self, profile_id: str) -> None:
        """Update the active profile ID and reload per-profile filter state.

        Must be called by MainWindow after every profile switch, before
        _propagate_db_to_filters injects the locked matrix tags.
        """
        self._profile_id = profile_id
        self._load_filter_state()

    def _update_delay_hint(self) -> None:
        """Show what a very low delay actually means, only while it is that low."""
        self.delay_hint_label.setVisible(
            self.delay_spin.value() < _LOW_DELAY_HINT_BELOW
        )

    def _update_estimate(self) -> None:
        """Refresh the "runs until roughly" line shown for an instant run.

        A scheduled run states its own end time, and a run with nothing loaded
        has nothing to estimate; in both cases the row is hidden.
        """
        if not hasattr(self, "_estimate_row_idx"):
            return
        if not self.is_instant or self._loaded_count <= 0:
            self._settings_form.setRowVisible(self._estimate_row_idx, False)
            return

        # The delay is a minimum interval, not an addition: a mail that takes
        # longer than the delay is simply followed at once. KI-Text is assumed
        # whenever the firm's mode allows it, so a template without the token
        # reads a little pessimistic at very low delays and never optimistic.
        per_mail = (
            _SECONDS_PER_MAIL_KI if self._ki_possible else _SECONDS_PER_MAIL_PLAIN
        )
        total_seconds = max(self.delay_spin.value(), per_mail) * self._loaded_count
        finish = datetime.now() + timedelta(seconds=total_seconds)
        hours, minutes = divmod(total_seconds // 60, 60)
        duration = (
            self.i18n.t(K.sending.estimate_duration_hm).format(
                hours=hours, mins=f"{minutes:02d}"
            )
            if hours
            else self.i18n.t(K.sending.estimate_duration_m).format(
                mins=minutes
            )
        )
        text = self.i18n.t(K.sending.estimate_finish).format(duration=duration, time=finish.strftime('%H:%M'))
        # The window closes at midnight, so a list that takes longer than that
        # will not finish today. Say so here rather than let the scheduler cut
        # the run short without warning.
        if finish.date() > datetime.now().date():
            text += " " + self.i18n.t(K.sending.estimate_past_midnight)
        self.estimate_label.setText(text)
        self._settings_form.setRowVisible(self._estimate_row_idx, True)

    # =========================================================================
    # SETTINGS / LOAD HANDLERS
    # =========================================================================

    def set_loaded(self, count: int) -> None:
        """Called by main_window after DB load completes."""
        i18n = self.i18n
        self._loaded_count = count
        if count == 0:
            text = i18n.t(K.sending.no_companies)
            self._filter_widget.set_failed_badge(0)
        else:
            text = i18n.t(K.sending.loaded_count, count=count)
        self._filter_widget.set_loaded_text(text)
        self._update_estimate()

    def set_failed_badge(self, count: int) -> None:
        """Show the failed-companies badge in the filter widget.

        Args:
            count: Number of loaded companies with a prior failed send.
        """
        self._filter_widget.set_failed_badge(count)

    def _on_save_settings(self):
        """[Button: Save Settings] Persist campaign settings to config file."""
        campaign = self.config.settings.campaign
        campaign.letter_1_days_before = self.letter1_days_spin.value()
        campaign.letter_2_days_before = self.letter2_days_spin.value()
        campaign.delay_between_emails = self.delay_spin.value()
        # Persist the user's own choice, not the checkbox: Test Mode forces the
        # box off, and saving while it is on must not erase what they picked.
        campaign.send_forms_enabled = self._send_forms_user_choice
        pins = self._keep_letter_date_pins()
        # The persistence payload is deliberately *not* get_settings(): that dict
        # is the per-run campaign snapshot, this one is what belongs to the firm
        # profile.  pdf_count stays out — it is a per-run override (see __init__).
        self.settings_saved.emit({
            "letter_1_days_before": self.letter1_days_spin.value(),
            "letter_2_days_before": self.letter2_days_spin.value(),
            "delay_between_emails": self.delay_spin.value(),
            "send_forms_enabled":   self._send_forms_user_choice,
            **pins,
        })
        save_settings(self, self.config)

    # =========================================================================
    # LETTER DATES
    # =========================================================================
    #
    # A letter date is always "N days before the day this campaign goes out".
    # The send date is today for an instant run and the chosen date for a
    # scheduled one, so both mode and date changes re-derive the pickers — but
    # only the ones the user has not set by hand.  A hand-picked date is the
    # user's answer to "which day did that letter carry?", and moving the
    # campaign to another day is no reason to overwrite it.

    def _letter_widgets(self, index: int) -> tuple[NoScrollSpinBox, QDateEdit]:
        """Return the (spinbox, date picker) pair for letter *index* (1 or 2)."""
        if index == 1:
            return self.letter1_days_spin, self.letter1_date_edit
        return self.letter2_days_spin, self.letter2_date_edit

    def _effective_send_date(self) -> date:
        """Return the day this campaign will actually be sent.

        Returns:
            Today for an instant run, the chosen date for a scheduled one.
        """
        if self.mode_now_radio.isChecked():
            return datetime.now().date()
        qd = self.schedule_date_edit.date()
        return date(qd.year(), qd.month(), qd.day())

    def _set_letter_date(self, index: int, value: date) -> None:
        """Write a letter date picker without triggering the sync handlers."""
        _, date_edit = self._letter_widgets(index)
        date_edit.blockSignals(True)
        date_edit.setDate(QDate(value.year, value.month, value.day))
        date_edit.blockSignals(False)

    def _set_letter_days(self, index: int, value: int) -> None:
        """Write a letter spinbox without triggering the sync handlers."""
        spin, _ = self._letter_widgets(index)
        spin.blockSignals(True)
        spin.setValue(value)
        spin.blockSignals(False)

    def _re_derive_letter_dates(self) -> None:
        """Re-apply the send date to both letter rows.

        Untouched rows follow their spinbox; hand-picked ones keep their date
        and have their spinbox re-read from it instead.
        """
        send_date = self._effective_send_date()
        for index in (1, 2):
            spin, date_edit = self._letter_widgets(index)
            if self._letter_touched[index]:
                qd = date_edit.date()
                picked = date(qd.year(), qd.month(), qd.day())
                self._set_letter_days(index, derive_days_before(send_date, picked))
            else:
                self._set_letter_date(index, derive_letter_date(send_date, spin.value()))

    def _restore_letter_date_pins(self, source: dict) -> None:
        """Re-apply hand-picked letter dates saved in an earlier session.

        Args:
            source: Mapping with optional ``letter_1_date`` / ``letter_2_date``
                ISO strings — a profile's ``campaign`` section or the config's.
        """
        send_date = self._effective_send_date()
        for index in (1, 2):
            pinned = usable_pin(source.get(f'letter_{index}_date'))
            if pinned is None:
                continue
            self._letter_touched[index] = True
            self._set_letter_date(index, pinned)
            self._set_letter_days(index, derive_days_before(send_date, pinned))

    def letter_date_pins(self) -> dict:
        """Return the letter dates that must outlive this session.

        Returns:
            ``{'letter_1_date': iso|None, 'letter_2_date': iso|None}`` — a date
            for every row the user set by hand, None for one still following
            its spinbox, so storing the result also clears a pin that was
            given back to the offset.
        """
        pins: dict = {}
        for index in (1, 2):
            key = f'letter_{index}_date'
            if not self._letter_touched[index]:
                pins[key] = None
                continue
            _, date_edit = self._letter_widgets(index)
            qd = date_edit.date()
            pins[key] = date(qd.year(), qd.month(), qd.day()).isoformat()
        return pins

    def _keep_letter_date_pins(self) -> dict:
        """Put :meth:`letter_date_pins` into the settings, unsaved, and return them."""
        pins = self.letter_date_pins()
        campaign = self.config.settings.campaign
        campaign.letter_1_date = pins["letter_1_date"]
        campaign.letter_2_date = pins["letter_2_date"]
        return pins

    def persist_letter_date_pins(self) -> None:
        """Save the pinned letter dates to the config and the active profile.

        Called on Save Settings and when a campaign is created: launching with
        a date is as deliberate an act as pressing Save, and the customer who
        reported this had done exactly that — picked 30.03, launched, and found
        31.03 in the form the next morning.
        """
        self.settings_saved.emit(self._keep_letter_date_pins())
        # No message on failure: it would hold up the start of the campaign.
        save_settings(self, self.config, quiet=True)

    def _on_letter_days_changed(self, index: int, days: int) -> None:
        """Spinbox edited → the date picker follows it again."""
        self._letter_touched[index] = False
        self._set_letter_date(index, derive_letter_date(self._effective_send_date(), days))

    def _on_letter_date_changed(self, index: int, qdate: QDate) -> None:
        """Date picker edited → remember the choice and re-read the offset."""
        self._letter_touched[index] = True
        picked = date(qdate.year(), qdate.month(), qdate.day())
        self._set_letter_days(index, derive_days_before(self._effective_send_date(), picked))

    def _on_mode_changed(self, _checked: bool) -> None:
        """Mode radio toggled → show/hide the schedule rows, restyle the button."""
        scheduled = self.mode_scheduled_radio.isChecked()
        self._settings_form.setRowVisible(self._schedule_date_row_idx, scheduled)
        self._settings_form.setRowVisible(self._window_row_idx, scheduled)
        self._re_derive_letter_dates()
        self.retranslate()  # also refreshes the estimate row
        self._apply_btn_theme(ThemeManager.instance().current_theme)

    @property
    def is_instant(self) -> bool:
        """True when the campaign should start now instead of on a chosen day."""
        return self.mode_now_radio.isChecked()

    def schedule_values(self) -> dict:
        """Return the campaign's date and time window.

        Instant runs are stamped at call time — the window opens this minute and
        is left open until midnight, since such a run ends with its own list.

        Returns:
            Dict with ``scheduled_date`` (ISO), ``time_start`` and ``time_end``.
        """
        if self.is_instant:
            now = datetime.now()
            return {
                "scheduled_date": now.date().isoformat(),
                "time_start": now.strftime("%H:%M"),
                "time_end": _INSTANT_WINDOW_END,
            }
        qd = self.schedule_date_edit.date()
        return {
            "scheduled_date": f"{qd.year():04d}-{qd.month():02d}-{qd.day():02d}",
            "time_start": self.window_start_edit.time().toString("HH:mm"),
            "time_end": self.window_end_edit.time().toString("HH:mm"),
        }

    @property
    def campaign_dates(self) -> dict:
        """Return {letter_1_date, letter_2_date} from the date pickers."""
        qd1 = self.letter1_date_edit.date()
        qd2 = self.letter2_date_edit.date()
        return {
            'letter_1_date': date(qd1.year(), qd1.month(), qd1.day()),
            'letter_2_date': date(qd2.year(), qd2.month(), qd2.day()),
        }

    def get_settings(self) -> dict:
        """Return current campaign settings dict from the UI controls."""
        return {
            'delay_between_emails':   self.delay_spin.value(),
            'letter_1_days_before':   self.letter1_days_spin.value(),
            'letter_2_days_before':   self.letter2_days_spin.value(),
            'pdf_count':              self.pdf_count,
        }

    def _select_pdf_count(self, count) -> None:
        """Select the combo entry whose data matches *count* (default 2)."""
        try:
            value = max(0, min(2, int(count)))
        except (TypeError, ValueError):
            value = 2
        idx = self.pdf_count_combo.findData(value)
        self.pdf_count_combo.setCurrentIndex(idx if idx >= 0 else self.pdf_count_combo.findData(2))

    @property
    def pdf_count(self) -> int:
        """Number of PDF letters (0/1/2) to attach for this campaign run."""
        data = self.pdf_count_combo.currentData()
        return int(data) if data is not None else 2

    def _apply_pdf_count_visibility(self) -> None:
        """Show only the letter-date rows whose PDF is actually attached.

        Kein PDF hides both dates, Nur PDF 1 hides Brief 2, PDF 1+2 shows both.
        Hidden pickers keep their values, so the data flow is unchanged.
        """
        if not hasattr(self, "_letter1_row_idx"):
            return
        count = self.pdf_count
        self._settings_form.setRowVisible(self._letter1_row_idx, count >= 1)
        self._settings_form.setRowVisible(self._letter2_row_idx, count >= 2)

    # =========================================================================
    # RETRANSLATE
    # =========================================================================

    def retranslate(self):
        """Update all labels and button text to the current language."""
        i18n = self.i18n

        # Filter widget
        self._filter_widget.retranslate()

        # Group titles
        self.step1_group.setTitle(i18n.t(K.campaign.step1_title))
        self.settings_group.setTitle(i18n.t(K.campaign.step2_title))

        # Settings group
        self.mode_label.setText(i18n.t(K.sending.mode_label))
        self.mode_now_radio.setText(i18n.t(K.sending.mode_now))
        self.mode_scheduled_radio.setText(i18n.t(K.sending.mode_scheduled))
        self.schedule_date_label.setText(i18n.t(K.sending.schedule_date_label))
        self.window_label.setText(i18n.t(K.sending.window_label))
        self.delay_label.setText(i18n.t(K.campaign.delay_seconds))
        self.delay_spin.setSuffix(f" {i18n.t(K.campaign.seconds)}")
        self.delay_hint_label.setText(i18n.t(K.campaign.delay_low_hint))
        # In scheduled mode the offset counts back from the send date, not from
        # today, so the suffix has to say which day it refers to.
        days_suffix = (
            i18n.t(K.campaign.days_before_send)
            if self.mode_scheduled_radio.isChecked()
            else i18n.t(K.campaign.days_ago)
        )
        self.letter1_label.setText(i18n.t(K.campaign.date_1))
        self.letter1_days_spin.setSuffix(f" {days_suffix}")
        self.letter2_label.setText(i18n.t(K.campaign.date_2))
        self.letter2_days_spin.setSuffix(f" {days_suffix}")
        self.save_settings_btn.setText(f"💾 {i18n.t(K.campaign.save_settings)}")
        self.preview_btn.setText(f"👁 {i18n.t(K.sending.preview)}")
        if self.is_instant:
            self.launch_btn.setText(f"▶ {i18n.t(K.sending.start_now)}")
        else:
            self.launch_btn.setText(f"📅 {i18n.t(K.sending.schedule)}")
        self._running_hint.setText(
            i18n.t(K.sending.campaign_active_hint)
        )
        self._update_send_forms_label()

        # PDF-count selector — keep the current selection across relabeling.
        self.pdf_count_label.setText(i18n.t(K.campaign.pdf_count_label))
        self.pdf_count_combo.setItemText(0, i18n.t(K.campaign.pdf_count_none))
        self.pdf_count_combo.setItemText(1, i18n.t(K.campaign.pdf_count_one))
        self.pdf_count_combo.setItemText(2, i18n.t(K.campaign.pdf_count_two))

        self._update_estimate()

    # =========================================================================
    # BUTTON HANDLERS
    # =========================================================================

    def _on_launch(self):
        """[Button: Start/Schedule] Ask MainWindow to create the campaign.

        Both modes create the same kind of campaign record; the flag only says
        whether its window opens now or on the chosen day.
        """
        self.launch_requested.emit(self.is_instant)

    def _on_send_forms_toggled(self, checked: bool) -> None:
        """Record a *user* toggle of the contact-forms checkbox.

        Test Mode moves the checkbox itself, so only changes made while the
        control is enabled count as the user's choice.

        Args:
            checked: New checkbox state.
        """
        if self.send_forms_checkbox.isEnabled():
            self._send_forms_user_choice = checked

    # =========================================================================
    # PUBLIC STATE METHODS
    # =========================================================================

    def _apply_btn_theme(self, _theme_name: str = "") -> None:
        """Re-apply button styles from the current theme."""
        c = ThemeManager.instance().colors
        # Green for an immediate send, blue for a planned one — the colour is
        # the second cue (after the label) for which one the button will do.
        launch_color = c['accent_green'] if self.is_instant else c['accent_blue']
        self.launch_btn.setStyleSheet(
            f"background-color: {launch_color}; color: white; font-size: 14px;"
            " padding: 10px; font-weight: bold;"
        )
        self.save_settings_btn.setStyleSheet(
            f"background-color: {c['accent_teal']}; color: white; font-size: 12px; padding: 6px;"
        )
        self.estimate_label.setStyleSheet(
            f"color: {c['accent_orange']}; font-size: 12px;"
        )
        self._running_hint.setStyleSheet(
            f"color: {c['accent_yellow']}; font-size: 12px; font-weight: bold;"
        )

    def set_campaign_active(self, active: bool) -> None:
        """Disable/enable the launch buttons based on whether a campaign is running.

        Args:
            active: True when a campaign is running (buttons disabled), False when idle.
        """
        c = ThemeManager.instance().colors
        self.launch_btn.setEnabled(not active)
        if active:
            disabled_css = (
                f"background-color: {c['bg_card']}; color: {c['text_disabled']};"
                " font-size: 14px; padding: 10px; font-weight: bold;"
            )
            self.launch_btn.setStyleSheet(disabled_css)
            self._running_hint.setVisible(True)
        else:
            self._apply_btn_theme()
            self._running_hint.setVisible(False)

    def set_locked(self, blocked: bool) -> None:
        """Disable/enable all controls while a conflicting campaign (forms) is running.

        Args:
            blocked: True to disable everything, False to restore idle state.
        """
        c = ThemeManager.instance().colors
        self._filter_widget.setEnabled(not blocked)
        self.settings_group.setEnabled(not blocked)
        if blocked:
            locked_css = (
                f"background-color: {c['bg_secondary']}; color: {c['text_disabled']};"
                " font-size: 14px; padding: 10px;"
            )
            self.launch_btn.setEnabled(False)
            self.launch_btn.setStyleSheet(locked_css)
        else:
            self.launch_btn.setEnabled(True)
            self._apply_btn_theme()

    def load_campaign_settings(self, campaign: dict) -> None:
        """Populate spinboxes and checkbox from a profile campaign dict.

        Args:
            campaign: Dict from profile.json['campaign'] with optional keys
                      letter_1_days_before, letter_2_days_before,
                      delay_between_emails, send_forms_enabled.
        """
        if "letter_1_days_before" in campaign:
            self.letter1_days_spin.setValue(int(campaign["letter_1_days_before"]))
        if "letter_2_days_before" in campaign:
            self.letter2_days_spin.setValue(int(campaign["letter_2_days_before"]))
        if "delay_between_emails" in campaign:
            self.delay_spin.setValue(int(campaign["delay_between_emails"]))
        if "send_forms_enabled" in campaign:
            self._send_forms_user_choice = bool(campaign["send_forms_enabled"])
            if self.send_forms_checkbox.isEnabled():
                self.send_forms_checkbox.setChecked(self._send_forms_user_choice)
        if "pdf_count" in campaign:
            self._select_pdf_count(campaign["pdf_count"])
        # The new profile brings its own offsets, so any date the user picked
        # by hand for the previous one is no longer theirs to keep — but the
        # dates this firm pinned itself are, so they go back in afterwards.
        self._letter_touched = {1: False, 2: False}
        self._re_derive_letter_dates()
        self._restore_letter_date_pins(campaign)

    def reset_for_profile(self) -> None:
        """Reset dynamic state when the active profile changes."""
        self._running_hint.setVisible(False)
        self.launch_btn.setEnabled(True)
        # A date chosen for the previous firm must not silently carry over.
        self.mode_now_radio.setChecked(True)
        self.schedule_date_edit.blockSignals(True)
        self.schedule_date_edit.setDate(QDate.currentDate())
        self.schedule_date_edit.blockSignals(False)
        self._apply_btn_theme()
        self._form_progress_bar.setVisible(False)
        self._form_progress_bar.setFormat("Forms: 0 ✅  0 ⏭  0 ❌")

    def set_test_mode(self, enabled: bool) -> None:
        """Force the contact-forms checkbox off while Test Mode is on.

        A test run diverts every email to the test address, but a contact form
        is submitted to the company's real website — there is no test address
        to divert it to.  So the checkbox is unchecked and locked for the whole
        of Test Mode, and the user's own choice is restored when it goes off.

        Args:
            enabled: True when the global Test Mode is on.
        """
        self._forms_locked_test_mode = bool(enabled)
        self._apply_send_forms_lock()

    def set_lead_mode(self, mode: str) -> None:
        """Force the contact-forms checkbox off in e-mail-only mode.

        A contact form is a page on the company's website, so it is
        unavailable exactly when the profile stops requiring one.

        Args:
            mode: A value from :mod:`shared.lead_mode`.
        """
        self._forms_locked_email_only = not allows_contact_forms(mode)
        self._apply_send_forms_lock()
        # The filter below this tab decides who the campaign writes to, so it
        # needs the same mode; forwarded here to keep one call site upstream.
        self._filter_widget.set_lead_mode(mode)
        self._ki_possible = allows_ki_text(mode)
        self._update_estimate()

    def _apply_send_forms_lock(self) -> None:
        """Enable or disable the contact-forms checkbox from both reasons."""
        locked = self._forms_locked_test_mode or self._forms_locked_email_only
        self.send_forms_checkbox.setEnabled(not locked)
        self.send_forms_checkbox.setChecked(
            False if locked else self._send_forms_user_choice
        )
        self.send_forms_checkbox_label.setEnabled(not locked)
        self._update_send_forms_label()

    def _send_forms_lock_reason(self) -> str:
        """Return why the contact-forms checkbox is locked, or "" when it is not.

        Test Mode wins when both hold: it is the one the user just toggled and
        can undo in one click.
        """
        if self._forms_locked_test_mode:
            return self.i18n.t(K.sending.forms_off_in_test_mode)
        if self._forms_locked_email_only:
            return self.i18n.t(K.sending.forms_off_in_email_only)
        return ""

    def _update_send_forms_label(self) -> None:
        """Label the contact-forms checkbox, naming whatever locked it."""
        text = self.i18n.t(K.sending.also_send_forms)
        reason = self._send_forms_lock_reason()
        if reason:
            text += " — " + reason
        self.send_forms_checkbox_label.setText(text)
        self.send_forms_checkbox.setToolTip(reason)

    @property
    def send_forms(self) -> bool:
        """True when the 'Also send contact forms' checkbox is checked."""
        return self.send_forms_checkbox.isChecked()

    def show_form_progress(self, visible: bool) -> None:
        """Show or hide the contact-form progress bar."""
        self._form_progress_bar.setVisible(visible)
        if visible:
            self._form_progress_bar.setFormat("Forms: 0 ✅  0 ⏭  0 ❌")

    def update_form_stats(self, sent: int, skipped: int, failed: int) -> None:
        """Update the form progress bar label with running totals.

        Called from the orchestrator when EmailWorker emits form_stats_update.

        Args:
            sent:    Number of forms successfully submitted.
            skipped: Number of forms skipped (no form found, captcha, etc.).
            failed:  Number of form submission failures.
        """
        total = sent + skipped + failed
        self._form_progress_bar.setRange(0, max(total, 1))
        self._form_progress_bar.setValue(sent)
        self._form_progress_bar.setFormat(
            f"Forms: {sent} ✅  {skipped} ⏭  {failed} ❌"
        )
