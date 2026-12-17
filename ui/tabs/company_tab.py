#!/usr/bin/env python3
"""
Company Settings Tab

Top bar  – profile selector (combobox + New / Delete / Apply)
Sections – Application Title | PDF Blank Template | PDF Margins |
           SMTP | Contact Form Sender | Gemini AI

Logo, footer text, and address template are no longer configured here —
they live inside the PDF blank template file.
"""

import re

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QGroupBox, QFormLayout, QLineEdit, QMessageBox,
    QFileDialog, QScrollArea, QFrame,
    QInputDialog, QComboBox, QTabWidget, QTextEdit, QListWidget,
    QToolButton, QMenu, QCompleter,
)
from PyQt6.QtCore import pyqtSignal, Qt, QTimer
from PyQt6.QtGui import QFont
import logging

from shared.campaign_settings import (
    BACKEND_SES,
    BACKEND_SMTP,
    KI_INTRO_PHRASE,
    MAIL_BACKEND,
    SILENT_BCC,
    delivery_credentials,
)
from shared.i18n import get_i18n
from shared.i18n_keys import K
from shared.attachment_library import AttachmentLibrary
from shared.lead_mode import (
    LEAD_MODE_EMAIL_ONLY,
    LEAD_MODE_WEBSITE,
    is_email_only,
    normalize,
)
from shared.profile_manager import ProfileConfigCorrupt
from shared.smtp_sender import normalize_bcc
from workers.mailbox_probe_worker import probe_imap, probe_smtp
from ui.widgets.async_probe import start_probe
from ui.widgets.no_scroll_spinbox import NoScrollDoubleSpinBox, NoScrollSpinBox
from ui.widgets.scoped_field import show_inherited
from ui.widgets.settings_group import hint_label, save_settings
from ui.theme import ThemeManager
from workers.ki_text import uses_ki_token

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Template placeholder validation (mirrors templates_tab.py)
# ---------------------------------------------------------------------------

_KNOWN_PLACEHOLDERS: frozenset[str] = frozenset({
    'firma', 'company_name', 'company_email', 'email',
    'website', 'about_url', 'services_url',
    'ceo_name', 'ceo_first_name', 'ceo_last_name', 'ceo_gender',
    'phone', 'mobile', 'country', 'industry',
    'plz', 'ort', 'city', 'strasse', 'address',
    'id', 'company_id',
    'datum_schreiben_1', 'datum_schreiben_2',
    'datum_email_1', 'uhrzeit_email_1',
    'datum_schreiben_1_iso', 'datum_schreiben_2_iso', 'datum_email_1_iso',
    'anrede_line', 'anrede_short',
    'terminlink',
    # The AI paragraph. Its absence here made every save of a template that
    # uses it warn about an "unknown" placeholder.
    'ki_url_text',
    'contact_form_found', 'contact_form_action',
})
_FORMAT_TAGS: frozenset[str] = frozenset({
    'right', 'center', 'left', 'br', 'blue', 'endif', 'endfor',
})
_VAR_RE = re.compile(r'\{([^{}]+)\}')


def _find_unknown_placeholders(content: str) -> list[str]:
    """Return variable names in *content* that are not in the known-valid set."""
    text = re.sub(r'\{#.*?#\}', '', content, flags=re.DOTALL)
    unknown: list[str] = []
    seen: set[str] = set()
    for m in _VAR_RE.finditer(text):
        expr = m.group(1).strip()
        if expr in _FORMAT_TAGS:
            continue
        if expr.startswith(('/', 'blank:', 'if ', 'for ', 'elif ', 'else')):
            continue
        var_name = expr.split('|')[0].strip()
        if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_.]*$', var_name):
            continue
        base = var_name.split('.')[0]
        if base not in _KNOWN_PLACEHOLDERS and base not in seen:
            seen.add(base)
            unknown.append(var_name)
    return unknown


# Explains the address.txt format in the Address Block editor. Placeholders are
# optional there: a profile may address a fixed department instead of a CEO.
_ADDRESS_HINT = (
    "This is the recipient block printed on the letter, used exactly as "
    "written. Replace any placeholder with fixed wording (e.g. \"Marketing "
    "Team\") when a profile should not address the managing director. Do not "
    "put your own return address here — that comes from the PDF letterhead. "
    "Up to {max_lines} lines are printed; the body text stays in place whatever "
    "you write."
)

# Placeholder body text for PDF margin preview — long enough to guarantee 2 pages.
_PREVIEW_LOREM = (
    "Sehr geehrter Herr Name,\n\n"
    "wir freuen uns, Ihnen mitteilen zu können, dass wir derzeit ein besonderes "
    "Angebot für Unternehmen wie Ihres haben. Im Rahmen unserer aktuellen Kampagne "
    "möchten wir Ihnen unsere Dienstleistungen vorstellen und die Möglichkeit einer "
    "Zusammenarbeit erörtern.\n\n"
    "Lorem ipsum dolor sit amet, consectetur adipiscing elit. Sed do eiusmod tempor "
    "incididunt ut labore et dolore magna aliqua. Ut enim ad minim veniam, quis nostrud "
    "exercitation ullamco laboris nisi ut aliquip ex ea commodo consequat.\n\n"
    "Duis aute irure dolor in reprehenderit in voluptate velit esse cillum dolore eu "
    "fugiat nulla pariatur. Excepteur sint occaecat cupidatat non proident, sunt in "
    "culpa qui officia deserunt mollit anim id est laborum.\n\n"
    "Wir würden uns sehr freuen, Ihnen in einem persönlichen Gespräch mehr über unsere "
    "Leistungen berichten zu können. Bitte zögern Sie nicht, uns unter der oben "
    "angegebenen Telefonnummer oder per E-Mail zu kontaktieren.\n\n"
    "Darüber hinaus möchten wir Sie auf unsere neuesten Entwicklungen aufmerksam machen. "
    "In den vergangenen Monaten haben wir erheblich in unsere Infrastruktur investiert "
    "und neue Technologien eingeführt, die es uns ermöglichen, unseren Kunden einen "
    "noch besseren Service zu bieten. Diese Investitionen spiegeln unser Engagement "
    "für Qualität und Innovation wider.\n\n"
    "Unser Team aus erfahrenen Fachleuten steht Ihnen jederzeit zur Verfügung, um "
    "Ihre Fragen zu beantworten und individuelle Lösungen für Ihre spezifischen "
    "Anforderungen zu entwickeln. Wir verstehen, dass jedes Unternehmen einzigartig "
    "ist, und passen unsere Dienstleistungen entsprechend an.\n\n"
    "Mit freundlichen Grüßen\n\n"
    "Ihr Team"
)


def _mono_font() -> QFont:
    return QFont("Consolas", 10)


class CompanyTab(QWidget):
    """Company settings with multi-profile support."""

    smtp_settings_saved  = pyqtSignal(dict)
    profile_list_changed = pyqtSignal()        # emitted after profile create or delete
    profile_renamed      = pyqtSignal(str, str)  # (old_name, new_name)
    profile_switched     = pyqtSignal(str)     # emitted when user picks a different profile
    # New lead mode of the ACTIVE profile, after it was saved. The user can
    # change the mode without switching profiles, and every tab that locks
    # something needs to hear about it there and then.
    lead_mode_changed    = pyqtSignal(str)

    def __init__(self, config, template_loader, profile_manager):
        super().__init__()
        self.config          = config
        self.template_loader = template_loader
        self.i18n            = get_i18n()
        self.profile_mgr     = profile_manager   # injected from MainWindow
        # Read-only, and only for the Profile Manager's counter columns; set by
        # MainWindow via set_db() so a DB reconnect can swap it.
        self._db             = None
        self._loading        = False   # guard against recursive UI updates
        self._dirty          = False   # unsaved changes on Settings tab
        self._attachment_library = AttachmentLibrary()  # shared static-file folder
        self._attachments: list[str] = []  # current firm's attachment basenames
        self._preview_dialog = None   # reference to open PDFPreviewDialog (or None)
        #: In-flight Test SMTP / Test IMAP runners, held until they answer:
        #: a runner that goes out of scope takes its pending signal with it.
        self._probes: set = set()
        self.editors: dict   = {}     # template_name → QTextEdit
        # One warning label per text-editor sub-tab; shown only in
        # e-mail-only mode, and only while a template still uses {ki_url_text}.
        self._ki_banners: list = []
        self._preview_timer  = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(400)
        self._preview_timer.timeout.connect(self._regenerate_preview)
        self.init_ui()
        self.refresh_for_profile()
        self.load_all_templates()

    # =========================================================================
    # UI CONSTRUCTION
    # =========================================================================

    def init_ui(self):
        outer = QVBoxLayout()
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.setLayout(outer)

        # ── Profile bar (non-scrolling) ───────────────────────────────────────
        bar_widget = QWidget()
        bar_widget.setStyleSheet(
            f"background-color: {ThemeManager.instance().color('bg_secondary')}; padding: 4px;"
        )
        bar = QHBoxLayout()
        bar.setContentsMargins(10, 6, 10, 6)
        bar_widget.setLayout(bar)

        self.profile_bar_label = QLabel()
        self.profile_bar_label.setStyleSheet("color: #aaa; font-size: 12px;")
        bar.addWidget(self.profile_bar_label)

        # Editable combo with contains-matching completer — with 80+ profiles
        # scrolling a plain dropdown is unusable, typing a fragment is not.
        self.profile_combo = QComboBox()
        self.profile_combo.setMinimumWidth(180)
        self.profile_combo.setEditable(True)
        self.profile_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        completer = self.profile_combo.completer()
        if completer is not None:
            completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
            completer.setFilterMode(Qt.MatchFlag.MatchContains)
            completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._populate_profile_combo()
        # activated (not currentTextChanged): editable combos emit text changes
        # on every keystroke — switching profiles mid-typing would be chaos.
        self.profile_combo.activated.connect(self._on_profile_combo_activated)
        line_edit = self.profile_combo.lineEdit()
        if line_edit is not None:
            line_edit.editingFinished.connect(self._on_profile_combo_editing_finished)
        bar.addWidget(self.profile_combo)

        self.manage_profiles_btn = QPushButton()
        self.manage_profiles_btn.clicked.connect(self._open_profile_manager)
        bar.addWidget(self.manage_profiles_btn)

        bar.addStretch()

        self.new_profile_btn = QPushButton()
        self.new_profile_btn.clicked.connect(self._new_profile)
        bar.addWidget(self.new_profile_btn)

        self.rename_profile_btn = QPushButton()
        self.rename_profile_btn.clicked.connect(self._rename_profile)
        bar.addWidget(self.rename_profile_btn)

        self.delete_profile_btn = QPushButton()
        self.delete_profile_btn.clicked.connect(self._delete_profile)
        bar.addWidget(self.delete_profile_btn)

        self.export_profiles_btn = QPushButton()
        self.export_profiles_btn.clicked.connect(self._export_profiles_excel)
        bar.addWidget(self.export_profiles_btn)

        self.import_profiles_btn = QPushButton()
        self.import_profiles_btn.clicked.connect(self._import_profiles_excel)
        bar.addWidget(self.import_profiles_btn)

        outer.addWidget(bar_widget)

        # ── Inner tabs: Settings | Email & Letters | Contact Forms ────────────
        self._inner_tabs = QTabWidget()
        outer.addWidget(self._inner_tabs)

        # Tab 0 wrapper — Settings (scrollable)
        _settings_widget = QWidget()
        _settings_outer = QVBoxLayout(_settings_widget)
        _settings_outer.setContentsMargins(0, 0, 0, 0)
        _settings_outer.setSpacing(0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        _settings_outer.addWidget(scroll)

        # One Save for the whole page, outside the scroll area so it stays
        # reachable from any group. The page has one dirty flag, so it gets
        # one Save - five per-group buttons each saved everything anyway, and
        # having five of them only hid which groups a press would touch. The
        # Gemini box keeps its own button: it is the one GLOBAL block here,
        # and a separate button is what makes that visible.
        save_bar = QWidget()
        save_bar.setStyleSheet(
            f"background-color: {ThemeManager.instance().color('bg_secondary')};"
        )
        save_bar_row = QHBoxLayout(save_bar)
        save_bar_row.setContentsMargins(12, 8, 12, 8)
        self.settings_dirty_label = hint_label()
        save_bar_row.addWidget(self.settings_dirty_label)
        save_bar_row.addStretch()
        self.save_settings_btn = QPushButton()
        self.save_settings_btn.clicked.connect(self._save_settings_page)
        self.save_settings_btn.setStyleSheet(_save_style())
        save_bar_row.addWidget(self.save_settings_btn)
        _settings_outer.addWidget(save_bar)

        self._inner_tabs.addTab(_settings_widget, "")

        content = QWidget()
        layout = QVBoxLayout()
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        content.setLayout(layout)
        scroll.setWidget(content)

        # ── Application Title ─────────────────────────────────────────────────
        self.title_group = QGroupBox()
        title_form = QFormLayout()
        self.title_group.setLayout(title_form)

        self.app_title_input = QLineEdit()
        self.app_title_label = QLabel()
        title_form.addRow(self.app_title_label, self.app_title_input)

        layout.addWidget(self.title_group)

        # ── Lead mode ─────────────────────────────────────────────────────────
        # Placed directly under the app title because it changes what several
        # settings below it mean. Item data carries the stored value, so the
        # visible label can be translated freely (same idiom as pdf_count).
        self.lead_mode_group = QGroupBox()
        lead_mode_layout = QVBoxLayout()
        self.lead_mode_group.setLayout(lead_mode_layout)

        lead_mode_row = QHBoxLayout()
        self.lead_mode_label = QLabel()
        lead_mode_row.addWidget(self.lead_mode_label)
        self.lead_mode_combo = QComboBox()
        self.lead_mode_combo.addItem("", LEAD_MODE_WEBSITE)
        self.lead_mode_combo.addItem("", LEAD_MODE_EMAIL_ONLY)
        lead_mode_row.addWidget(self.lead_mode_combo, 1)
        lead_mode_layout.addLayout(lead_mode_row)

        # Warning surface #1: says in full what each mode turns on and off.
        self.lead_mode_hint = hint_label()
        lead_mode_layout.addWidget(self.lead_mode_hint)
        self.lead_mode_combo.currentIndexChanged.connect(self._on_lead_mode_combo_changed)

        layout.addWidget(self.lead_mode_group)

        # ── PDF Blank Template ────────────────────────────────────────────────
        self.pdf_blank_group = QGroupBox()
        pdf_blank_layout = QVBoxLayout()
        self.pdf_blank_group.setLayout(pdf_blank_layout)

        # Page 1 blank row
        blank1_row = QHBoxLayout()
        self.pdf_blank1_label = QLabel()
        blank1_row.addWidget(self.pdf_blank1_label)
        self.pdf_blank1_filename = hint_label()
        blank1_row.addWidget(self.pdf_blank1_filename, 1)
        self.browse_blank1_btn = QPushButton()
        self.browse_blank1_btn.clicked.connect(lambda: self._browse_blank_pdf(1))
        blank1_row.addWidget(self.browse_blank1_btn)
        pdf_blank_layout.addLayout(blank1_row)

        # Page 2+ blank row
        blank2_row = QHBoxLayout()
        self.pdf_blank2_label = QLabel()
        blank2_row.addWidget(self.pdf_blank2_label)
        self.pdf_blank2_filename = hint_label()
        blank2_row.addWidget(self.pdf_blank2_filename, 1)
        self.browse_blank2_btn = QPushButton()
        self.browse_blank2_btn.clicked.connect(lambda: self._browse_blank_pdf(2))
        blank2_row.addWidget(self.browse_blank2_btn)
        pdf_blank_layout.addLayout(blank2_row)

        # Firm default: how many PDF letters to attach to each campaign email.
        # The Email Campaign tab can override this per run. Item data = 0/1/2.
        pdf_count_row = QHBoxLayout()
        self.pdf_count_label = QLabel()
        pdf_count_row.addWidget(self.pdf_count_label)
        self.pdf_count_combo = QComboBox()
        self.pdf_count_combo.addItem("", 0)
        self.pdf_count_combo.addItem("", 1)
        self.pdf_count_combo.addItem("", 2)
        pdf_count_row.addWidget(self.pdf_count_combo, 1)
        pdf_blank_layout.addLayout(pdf_count_row)

        layout.addWidget(self.pdf_blank_group)

        # ── Email Attachments (static per-firm files) ─────────────────────────
        self.attachments_group = QGroupBox()
        att_layout = QVBoxLayout()
        self.attachments_group.setLayout(att_layout)
        self.attachments_hint = hint_label()
        att_layout.addWidget(self.attachments_hint)
        self.attachments_list = QListWidget()
        self.attachments_list.setSelectionMode(
            QListWidget.SelectionMode.ExtendedSelection
        )
        self.attachments_list.setMaximumHeight(120)
        att_layout.addWidget(self.attachments_list)
        att_btn_row = QHBoxLayout()
        self.add_attachment_btn = QPushButton()
        self.add_attachment_btn.clicked.connect(self._add_attachments)
        self.remove_attachment_btn = QPushButton()
        self.remove_attachment_btn.clicked.connect(self._remove_attachments)
        att_btn_row.addWidget(self.add_attachment_btn)
        att_btn_row.addWidget(self.remove_attachment_btn)
        att_btn_row.addStretch()
        att_layout.addLayout(att_btn_row)
        layout.addWidget(self.attachments_group)

        # ── PDF Margins ───────────────────────────────────────────────────────
        self.pdf_margins_group = QGroupBox()
        margins_form = QFormLayout()
        self.pdf_margins_group.setLayout(margins_form)

        def _mm_spinbox(default: float) -> NoScrollDoubleSpinBox:
            sb = NoScrollDoubleSpinBox()
            sb.setRange(0.0, 100.0)
            sb.setSingleStep(0.5)
            sb.setDecimals(1)
            sb.setSuffix(" mm")
            sb.setValue(default)
            return sb

        self.pdf_margin_left_label = QLabel()
        self.pdf_margin_left_input = _mm_spinbox(25.0)
        margins_form.addRow(self.pdf_margin_left_label, self.pdf_margin_left_input)

        self.pdf_margin_right_label = QLabel()
        self.pdf_margin_right_input = _mm_spinbox(20.0)
        margins_form.addRow(self.pdf_margin_right_label, self.pdf_margin_right_input)

        self.pdf_margin_top_p1_label = QLabel()
        self.pdf_margin_top_p1_input = _mm_spinbox(50.0)
        margins_form.addRow(self.pdf_margin_top_p1_label, self.pdf_margin_top_p1_input)

        self.pdf_margin_top_p2_label = QLabel()
        self.pdf_margin_top_p2_input = _mm_spinbox(25.0)
        margins_form.addRow(self.pdf_margin_top_p2_label, self.pdf_margin_top_p2_input)

        self.pdf_margin_bottom_label = QLabel()
        self.pdf_margin_bottom_input = _mm_spinbox(28.0)
        margins_form.addRow(self.pdf_margin_bottom_label, self.pdf_margin_bottom_input)

        self.pdf_address_gap_label = QLabel()
        self.pdf_address_gap_input = _mm_spinbox(28.0)
        margins_form.addRow(self.pdf_address_gap_label, self.pdf_address_gap_input)

        margins_btn_row = QHBoxLayout()
        self.preview_margins_btn = QPushButton()
        self.preview_margins_btn.clicked.connect(self._preview_pdf_margins)
        self.preview_margins_btn.setStyleSheet(
            "background-color: #607D8B; color: white; "
            "font-weight: bold; padding: 6px 20px; border-radius: 4px;"
        )
        margins_btn_row.addWidget(self.preview_margins_btn)
        margins_btn_row.addStretch()
        margins_form.addRow("", margins_btn_row)

        # Connect all margin spinboxes to the debounce timer for live preview
        for _sb in (
            self.pdf_margin_left_input, self.pdf_margin_right_input,
            self.pdf_margin_top_p1_input, self.pdf_margin_top_p2_input,
            self.pdf_margin_bottom_input, self.pdf_address_gap_input,
        ):
            _sb.valueChanged.connect(self._preview_timer.start)

        layout.addWidget(self.pdf_margins_group)

        # ── Absender — the identity this firm sends as ────────────────────────
        # First on the page and its own group: under Amazon SES this is the
        # only part of "mail setup" that still decides whether a campaign can
        # go out at all. The SMTP box below it is the legacy transport, and the
        # IMAP box is where answers are read — three different questions that
        # used to sit in one list of sixteen rows.
        self.sending_group = QGroupBox()
        sending_form = QFormLayout()
        self.sending_group.setLayout(sending_form)

        # The domains Amazon SES is verified for. Domains and not addresses
        # because that is what SES actually checks — an identity covers every
        # mailbox on it, so the mailbox name stays typed by hand and this list
        # only settles the half that has to be right.
        self.ses_domain_combo = QComboBox()
        self.ses_domain_combo.activated.connect(self._apply_domain)
        self.ses_domain_label = QLabel()
        sending_form.addRow(self.ses_domain_label, self.ses_domain_combo)

        self.from_email_input = QLineEdit(self.config.settings.smtp.from_email)
        self.from_email_label = QLabel()
        sending_form.addRow(self.from_email_label, self.from_email_input)

        # Whether Amazon SES would accept THIS address. Hidden unless there is
        # something wrong, like the reply-mailbox hint further down: a line
        # that is always on stops being read. Purely a cache lookup — this tab
        # never calls AWS, and a cold cache stays silent rather than showing a
        # verdict it does not have.
        self.ses_status_label = QLabel()
        self.ses_status_label.setWordWrap(True)
        self.ses_status_label.setStyleSheet(
            "color: #D08000; font-size: 11px; padding: 2px 0;"
        )
        self.ses_status_label.setVisible(False)
        sending_form.addRow("", self.ses_status_label)

        self.from_name_input = QLineEdit(self.config.settings.smtp.from_name)
        self.from_name_label = QLabel()
        sending_form.addRow(self.from_name_label, self.from_name_input)

        self.silent_bcc_input = QLineEdit()
        self.silent_bcc_input.setPlaceholderText(
            self.i18n.t(K.settings.silent_bcc_ph)
        )
        self.silent_bcc_input.setToolTip(
            self.i18n.t(K.settings.silent_bcc_tip)
        )
        self.silent_bcc_label = QLabel()
        sending_form.addRow(self.silent_bcc_label, self.silent_bcc_input)
        # Saved on its own as soon as the user leaves the field — see
        # _auto_save_silent_bcc for why this one field does not wait for Save.
        self.silent_bcc_input.editingFinished.connect(self._auto_save_silent_bcc)

        layout.addWidget(self.sending_group)

        # ── Kampagne — what the mail says ─────────────────────────────────────
        # Nothing to do with a transport; these sat in the SMTP box only
        # because everything did.
        self.campaign_text_group = QGroupBox()
        campaign_form = QFormLayout()
        self.campaign_text_group.setLayout(campaign_form)

        self.email_subject_input = QLineEdit(self.config.settings.campaign.email_subject)
        self.email_subject_label = QLabel()
        campaign_form.addRow(self.email_subject_label, self.email_subject_input)

        self.terminlink_input = QLineEdit(self.config.settings.campaign.terminlink)
        self.terminlink_input.setPlaceholderText("https://calendly.com/your-name/30min")
        self.terminlink_label = QLabel()
        campaign_form.addRow(self.terminlink_label, self.terminlink_input)

        layout.addWidget(self.campaign_text_group)

        # ── Antworten (IMAP) — where this firm's answers are read ─────────────
        # The mailbox the From address's replies arrive in. Empty fields fall
        # back to the SMTP values below; a shared relay login usually is NOT
        # that mailbox.
        self.imap_group = QGroupBox()
        imap_form = QFormLayout()
        self.imap_group.setLayout(imap_form)

        self.imap_host_input = QLineEdit()
        self.imap_host_label = QLabel()
        imap_form.addRow(self.imap_host_label, self.imap_host_input)
        self.imap_user_input = QLineEdit()
        self.imap_user_label = QLabel()
        imap_form.addRow(self.imap_user_label, self.imap_user_input)
        self.imap_pass_input = QLineEdit()
        self.imap_pass_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.imap_pass_label = QLabel()
        imap_pass_row = QHBoxLayout()
        imap_pass_row.addWidget(self.imap_pass_input, stretch=1)
        self.test_imap_btn = QPushButton()
        self.test_imap_btn.clicked.connect(self._test_imap)
        imap_pass_row.addWidget(self.test_imap_btn)
        imap_form.addRow(self.imap_pass_label, imap_pass_row)
        # Live verdict of the same check a followup runs first: shown while
        # the reply mailbox is not set up, hidden once it is.
        self.imap_status_label = QLabel()
        self.imap_status_label.setWordWrap(True)
        self.imap_status_label.setStyleSheet(
            "color: #D08000; font-size: 11px; padding: 2px 0;"
        )
        imap_form.addRow("", self.imap_status_label)

        layout.addWidget(self.imap_group)

        # ── SMTP — the legacy transport, and the reply mailbox's login ────────
        self.smtp_group = QGroupBox()
        smtp_form = QFormLayout()
        self.smtp_group.setLayout(smtp_form)

        self.smtp_host_input = QLineEdit(self.config.settings.smtp.host)
        self.smtp_host_label = QLabel()
        smtp_form.addRow(self.smtp_host_label, self.smtp_host_input)

        self.smtp_port_input = NoScrollSpinBox()
        self.smtp_port_input.setRange(1, 65535)
        self.smtp_port_input.setValue(self.config.settings.smtp.port)
        self.smtp_port_label = QLabel()
        smtp_form.addRow(self.smtp_port_label, self.smtp_port_input)

        self.smtp_user_input = QLineEdit(self.config.settings.smtp.user)
        self.smtp_user_label = QLabel()
        smtp_form.addRow(self.smtp_user_label, self.smtp_user_input)

        self.smtp_pass_input = QLineEdit(self.config.settings.smtp.password)
        self.smtp_pass_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.smtp_pass_label = QLabel()
        smtp_form.addRow(self.smtp_pass_label, self.smtp_pass_input)

        smtp_btn_row = QHBoxLayout()
        self.test_smtp_btn = QPushButton()
        self.test_smtp_btn.clicked.connect(self._test_smtp)
        smtp_btn_row.addWidget(self.test_smtp_btn)
        smtp_btn_row.addStretch()
        smtp_form.addRow("", smtp_btn_row)

        self.smtp_plaintext_warn = QLabel()
        self.smtp_plaintext_warn.setWordWrap(True)
        self.smtp_plaintext_warn.setStyleSheet(
            "background-color: #2A1500; padding: 4px 8px; color: #AA7700; "
            "border-radius: 3px; font-size: 11px;"
        )
        self.smtp_plaintext_warn.setVisible(bool(self.smtp_pass_input.text()))
        smtp_form.addRow("", self.smtp_plaintext_warn)
        self.smtp_pass_input.textChanged.connect(
            lambda t: self.smtp_plaintext_warn.setVisible(bool(t))
        )

        # Shown only while Amazon SES is the delivery backend. Without it these
        # fields look dead - nothing on the send path reads them any more - and
        # the next person to tidy them up silently breaks reply detection,
        # because this is also the mailbox the answers are read from
        # (shared.reply_mailbox, rung 3).
        self.smtp_backend_note = QLabel()
        self.smtp_backend_note.setWordWrap(True)
        # A plain hint, not a warning box. Nothing is wrong when this shows -
        # it explains why the fields above are still here - and the amber
        # block it used to be shouted louder than the password warning right
        # above it, which IS one. Same muted style as the other explanatory
        # lines in the app.
        self.smtp_backend_note.setStyleSheet(
            "color: #888; font-size: 11px; padding: 2px 0;"
        )
        smtp_form.addRow("", self.smtp_backend_note)

        layout.addWidget(self.smtp_group)

        # Wired after every field exists, since the hints read several of them.
        for _w in (self.smtp_host_input, self.smtp_user_input, self.smtp_pass_input,
                   self.from_email_input, self.imap_host_input, self.imap_user_input,
                   self.imap_pass_input):
            _w.textChanged.connect(self._update_imap_hint)
        self.from_email_input.textChanged.connect(self._update_ses_hint)

        # ── Contact Form Sender ───────────────────────────────────────────────
        self.sender_group = QGroupBox()
        sender_form = QFormLayout()
        self.sender_group.setLayout(sender_form)

        self.sender_name_input    = QLineEdit()
        self.sender_name_label    = QLabel()
        sender_form.addRow(self.sender_name_label, self.sender_name_input)

        self.sender_email_input   = QLineEdit()
        self.sender_email_label   = QLabel()
        sender_form.addRow(self.sender_email_label, self.sender_email_input)

        self.sender_phone_input   = QLineEdit()
        self.sender_phone_label   = QLabel()
        sender_form.addRow(self.sender_phone_label, self.sender_phone_input)

        self.sender_company_input = QLineEdit()
        self.sender_company_label = QLabel()
        sender_form.addRow(self.sender_company_label, self.sender_company_input)

        self.sender_website_input = QLineEdit()
        self.sender_website_label = QLabel()
        sender_form.addRow(self.sender_website_label, self.sender_website_input)

        layout.addWidget(self.sender_group)


        # KI-Text opening, this firm only. The phrase above is the default for
        # every profile; this one overrides it for the selected firm, exactly
        # as a profile's Gemini key overrides the global key. Empty = follow
        # the global phrase, which is why the field shows it as placeholder.
        self.ki_intro_profile_group = QGroupBox()
        ki_intro_layout = QVBoxLayout()
        self.ki_intro_profile_group.setLayout(ki_intro_layout)

        self.ki_intro_profile_hint = hint_label()
        ki_intro_layout.addWidget(self.ki_intro_profile_hint)

        ki_intro_row = QHBoxLayout()
        self.ki_intro_profile_input = QLineEdit()
        self.ki_intro_profile_clear_btn = QPushButton()
        self.ki_intro_profile_clear_btn.clicked.connect(
            lambda: self.ki_intro_profile_input.clear()
        )
        ki_intro_row.addWidget(self.ki_intro_profile_input, 1)
        ki_intro_row.addWidget(self.ki_intro_profile_clear_btn)
        ki_intro_layout.addLayout(ki_intro_row)

        layout.addWidget(self.ki_intro_profile_group)

        # ── Email Signature ───────────────────────────────────────────────────
        self.signature_group = QGroupBox()
        signature_layout = QVBoxLayout()
        self.signature_group.setLayout(signature_layout)

        self.signature_info_label = hint_label()
        signature_layout.addWidget(self.signature_info_label)

        sig_btn_row = QHBoxLayout()
        self.signature_status_label = QLabel()
        self.signature_status_label.setStyleSheet("font-size: 11px;")
        sig_btn_row.addWidget(self.signature_status_label, 1)

        self.edit_signature_btn = QPushButton()
        self.edit_signature_btn.clicked.connect(self._open_signature_editor)
        self.edit_signature_btn.setStyleSheet(
            "background-color: #5C6BC0; color: white; "
            "font-weight: bold; padding: 8px 20px; border-radius: 4px;"
        )
        sig_btn_row.addWidget(self.edit_signature_btn)
        signature_layout.addLayout(sig_btn_row)

        layout.addWidget(self.signature_group)
        layout.addStretch()

        # Tab 1: Email & Letters template editors
        self._inner_tabs.addTab(
            self._build_template_tab(
                ['email_1', 'email_2', 'letter_1', 'letter_2'], kind='email'
            ),
            "",
        )
        # Tab 2: Contact Form template editors
        self._inner_tabs.addTab(
            self._build_template_tab(['contact_max'], kind='forms'),
            "",
        )
        # Tab 3: PDF recipient address block (per profile, like every template)
        self._inner_tabs.addTab(
            self._build_template_tab(['address'], kind='address'),
            "",
        )

        # Guard tab switches when Settings tab has unsaved changes
        self._inner_tabs.currentChanged.connect(self._on_inner_tab_changing)

        # Dirty tracking — connect all Settings-tab inputs.
        # silent_bcc_input is deliberately absent: it persists itself on
        # editingFinished, so flagging it here would raise a false
        # "unsaved changes" prompt for a value already on disk.
        for _w in (
            self.app_title_input,
            self.smtp_host_input, self.smtp_user_input,
            self.smtp_pass_input, self.from_email_input,
            self.imap_host_input, self.imap_user_input, self.imap_pass_input,
            self.from_name_input, self.email_subject_input,
            self.terminlink_input,
            self.sender_name_input, self.sender_email_input,
            self.sender_phone_input, self.sender_company_input,
            self.sender_website_input,
            self.ki_intro_profile_input,
        ):
            _w.textChanged.connect(self._mark_dirty)
        self.smtp_port_input.valueChanged.connect(self._mark_dirty)
        for _sb in (
            self.pdf_margin_left_input, self.pdf_margin_right_input,
            self.pdf_margin_top_p1_input, self.pdf_margin_top_p2_input,
            self.pdf_margin_bottom_input, self.pdf_address_gap_input,
        ):
            _sb.valueChanged.connect(self._mark_dirty)
        self.pdf_count_combo.currentIndexChanged.connect(self._mark_dirty)

        self.retranslate()

    # =========================================================================
    # PROFILE MANAGEMENT
    # =========================================================================

    def _populate_profile_combo(self) -> None:
        """Fill the profile combobox with current profiles (blocks signals)."""
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        self.profile_combo.addItems(self.profile_mgr.list_profiles())
        self.profile_combo.setCurrentText(self.profile_mgr.get_active_profile())
        self.profile_combo.blockSignals(False)

    def _on_profile_combo_activated(self, index: int) -> None:
        """Handle user picking a profile from the combo dropdown/completer."""
        name = self.profile_combo.itemText(index)
        if not name or name == self.profile_mgr.get_active_profile():
            return
        self.profile_switched.emit(name)

    def _on_profile_combo_editing_finished(self) -> None:
        """Snap free-typed text back to a real profile (or the active one)."""
        text = self.profile_combo.currentText().strip()
        profiles = self.profile_mgr.list_profiles()
        if text in profiles:
            if text != self.profile_mgr.get_active_profile():
                self.profile_switched.emit(text)
        else:
            # Unknown text — restore the active profile name in the editor
            self.profile_combo.blockSignals(True)
            self.profile_combo.setCurrentText(self.profile_mgr.get_active_profile())
            self.profile_combo.blockSignals(False)

    def set_db(self, db_manager) -> None:
        """Attach (or replace) the DB manager used by the Profile Manager.

        Args:
            db_manager: Connected manager, or None when the DB is unavailable.
                Only read-only profile counters use it; every other feature of
                this tab works without one.
        """
        self._db = db_manager

    def _open_profile_manager(self) -> None:
        """Open the table-based profile manager dialog (80+ profiles friendly)."""
        from controllers.stats_controller import StatsController
        from ui.dialogs.profile_manager_dialog import ProfileManagerDialog

        # Built per opening from the current _db, so a reconnect (set_db) is
        # picked up without a controller to refresh.
        stats = StatsController(self._db, self.config) if self._db is not None else None
        dlg = ProfileManagerDialog(self.profile_mgr, parent=self, stats=stats)
        # Signal chaining: the dialog announces mutations, CompanyTab re-emits
        # its own signals so MainWindow reacts exactly as for the bar buttons.
        dlg.profile_apply_requested.connect(self.profile_switched)
        dlg.profiles_changed.connect(self.profile_list_changed)
        dlg.profile_renamed.connect(self.profile_renamed)
        dlg.profile_renamed.connect(lambda *_: self.profile_list_changed.emit())
        dlg.exec()
        self._populate_profile_combo()

    def refresh_profile_list(self) -> None:
        """Refresh the profile combo after create / rename / delete.

        Called by MainWindow after profile_list_changed or profile_renamed signals.
        """
        self._populate_profile_combo()
        self.refresh_for_profile()

    def refresh_for_profile(self):
        """Reload all UI fields from the currently active profile."""
        name = self.profile_mgr.get_active_profile()
        self._populate_profile_combo()
        self._load_profile_into_ui(name)

    def _load_profile_into_ui(self, name: str):
        """Populate all fields from the given profile."""
        if not name:
            return
        self._loading = True
        try:
            data = self.profile_mgr.load_profile_for_display(name)
        except Exception as e:
            logger.warning(f"Could not load profile '{name}': {e}")
            self._loading = False
            return
        try:
            self.app_title_input.setText(data.get("app_title", ""))

            sender = data.get("sender", {})
            self.sender_name_input.setText(sender.get("name", ""))
            self.sender_email_input.setText(sender.get("email", ""))
            self.sender_phone_input.setText(sender.get("phone", ""))
            self.sender_company_input.setText(sender.get("company", ""))
            self.sender_website_input.setText(sender.get("website", ""))

            smtp = data.get("smtp", {})
            self.smtp_host_input.setText(smtp.get("host", ""))
            self.smtp_port_input.setValue(int(smtp.get("port", 587)))
            self.smtp_user_input.setText(smtp.get("user", ""))
            self.smtp_pass_input.setText(smtp.get("password", ""))
            self.from_email_input.setText(smtp.get("from_email", ""))
            self.from_name_input.setText(smtp.get("from_name", ""))
            self.silent_bcc_input.setText(", ".join(normalize_bcc(smtp.get("silent_bcc"))))
            self._update_silent_bcc_placeholder()
            self.imap_host_input.setText(smtp.get("imap_host", "") or "")
            self.imap_user_input.setText(smtp.get("imap_user", "") or "")
            self.imap_pass_input.setText(smtp.get("imap_password", "") or "")
            self._update_imap_placeholders()

            campaign = data.get("campaign", {})
            self.email_subject_input.setText(campaign.get("email_subject", ""))
            self.terminlink_input.setText(campaign.get("terminlink", ""))
            self._select_pdf_count(campaign.get("pdf_count", 2))
            self._select_lead_mode(campaign.get("lead_mode"))

            self._attachments = list(data.get("attachments", []))
            self._refresh_attachments_list()

            self.ki_intro_profile_input.setText(
                self.profile_mgr.get_ki_intro_phrase(name)
            )
            self._refresh_ki_intro_placeholder()

            # PDF blank template filenames
            not_uploaded = self.i18n.t(K.company.pdf_blank_not_uploaded)
            for page_num, label in ((1, self.pdf_blank1_filename), (2, self.pdf_blank2_filename)):
                p = self.profile_mgr.get_blank_pdf_path(name, page_num)
                label.setText(p.name if p else not_uploaded)

            # PDF margins
            pdf_margins: dict = data["pdf_margins"]
            self.pdf_margin_left_input.setValue(float(pdf_margins.get("margin_left_mm", 25.0)))
            self.pdf_margin_right_input.setValue(float(pdf_margins.get("margin_right_mm", 20.0)))
            self.pdf_margin_top_p1_input.setValue(float(pdf_margins.get("margin_top_p1_mm", 50.0)))
            self.pdf_margin_top_p2_input.setValue(float(pdf_margins.get("margin_top_p2_mm", 25.0)))
            self.pdf_margin_bottom_input.setValue(float(pdf_margins.get("margin_bottom_mm", 28.0)))
            self.pdf_address_gap_input.setValue(float(pdf_margins.get("address_gap_mm", 28.0)))

            # Signature status
            self._refresh_signature_status()
        finally:
            self._loading = False
            self._dirty = False

    def _select_pdf_count(self, count) -> None:
        """Select the PDF-count combo entry whose data matches *count* (default 2)."""
        try:
            value = max(0, min(2, int(count)))
        except (TypeError, ValueError):
            value = 2
        idx = self.pdf_count_combo.findData(value)
        self.pdf_count_combo.setCurrentIndex(idx if idx >= 0 else self.pdf_count_combo.findData(2))

    def _current_pdf_count(self) -> int:
        """Return the currently selected firm-default PDF count (0/1/2)."""
        data = self.pdf_count_combo.currentData()
        return int(data) if data is not None else 2

    def _select_lead_mode(self, mode) -> None:
        """Select the lead-mode entry for *mode*, falling back to the default.

        Args:
            mode: Value read from profile.json; anything unknown selects the
                strict default rather than the relaxed mode.
        """
        idx = self.lead_mode_combo.findData(normalize(mode))
        self.lead_mode_combo.setCurrentIndex(
            idx if idx >= 0 else self.lead_mode_combo.findData(LEAD_MODE_WEBSITE)
        )
        self._update_lead_mode_hint()

    def _current_lead_mode(self) -> str:
        """Return the lead mode selected in the combo."""
        return normalize(self.lead_mode_combo.currentData())

    def _on_lead_mode_combo_changed(self) -> None:
        """Refresh the explanation and the template banner as the user chooses."""
        self._update_lead_mode_hint()
        self._refresh_ki_banner()
        self._mark_dirty()

    def _update_lead_mode_hint(self) -> None:
        """Spell out what the selected mode switches on and off."""
        i18n = self.i18n
        if is_email_only(self._current_lead_mode()):
            text = i18n.t(K.company.lead_mode_hint_email_only)
        else:
            text = i18n.t(K.company.lead_mode_hint_website)
        self.lead_mode_hint.setText(text)

    # =========================================================================
    # EMAIL ATTACHMENTS (static per-firm files)
    # =========================================================================

    def _refresh_attachments_list(self) -> None:
        """Repopulate the attachments list widget from self._attachments."""
        self.attachments_list.clear()
        missing = self.i18n.t(K.company.attachment_missing)
        for name in self._attachments:
            path = self._attachment_library.path_for(name)
            if path.is_file():
                kb = max(1, path.stat().st_size // 1024)
                self.attachments_list.addItem(f"{name}  ({kb} KB)")
            else:
                self.attachments_list.addItem(f"{name}  ({missing})")

    def _add_attachments(self) -> None:
        """[Button] Pick files (from the shared library first) and attach them.

        Files chosen outside the library are copied in; the firm's list is
        persisted immediately since the underlying file copy already happened.
        """
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            self.i18n.t(K.company.attachment_add),
            str(self._attachment_library.dir),
            self.i18n.t(K.company.attachment_filter),
        )
        if not paths:
            return
        added = self._attachment_library.import_files(paths)
        for name in added:
            if name not in self._attachments:
                self._attachments.append(name)
        self._persist_attachments()
        self._refresh_attachments_list()

    def _remove_attachments(self) -> None:
        """[Button] Detach the selected files from this firm (library kept)."""
        rows = sorted((i.row() for i in self.attachments_list.selectedIndexes()), reverse=True)
        if not rows:
            return
        for row in rows:
            if 0 <= row < len(self._attachments):
                del self._attachments[row]
        self._persist_attachments()
        self._refresh_attachments_list()

    def _persist_attachments(self) -> None:
        """Write the current firm's attachment list to profile.json immediately."""
        try:
            self.profile_mgr.save_attachments(self._selected_profile(), self._attachments)
        except Exception as e:
            logger.warning(f"Failed to save attachments: {e}")

    # =========================================================================
    # DIRTY TRACKING
    # =========================================================================

    def _mark_dirty(self) -> None:
        """Mark Settings tab as having unsaved changes (ignored during load)."""
        if not self._loading:
            self._dirty = True
            self._refresh_dirty_label()

    def _clear_dirty(self) -> None:
        self._dirty = False
        self._refresh_dirty_label()

    def _refresh_dirty_label(self) -> None:
        """Say in the save bar whether anything is waiting to be written.

        The page saves as a whole, so the only thing the user needs to know is
        whether there is anything to save at all.
        """
        if not hasattr(self, "settings_dirty_label"):
            return
        self.settings_dirty_label.setText(
            self.i18n.t(K.company.unsaved_hint)
            if self._dirty else ""
        )

    def _auto_save_silent_bcc(self) -> None:
        """Persist the Silent BCC field as soon as the user leaves it.

        Every other SMTP field waits for the Save button, but this one is
        typically edited alone and was the only input not covered by dirty
        tracking: a typed address was dropped without warning on the next tab
        switch, and the firm silently kept inheriting the global monitoring
        list. Writing it on focus-out removes the failure mode entirely
        instead of adding one more thing the user has to remember.

        Only the ``silent_bcc`` key is written — ``save_smtp`` merges, so a
        half-edited host or password in the same form is never persisted.
        """
        if self._loading:
            return

        name = self._selected_profile()
        addresses = normalize_bcc(self.silent_bcc_input.text())
        try:
            self.profile_mgr.save_smtp(name, {"silent_bcc": addresses}, {})
        except (OSError, ProfileConfigCorrupt) as exc:
            logger.warning(f"Auto-save of Silent BCC for '{name}' failed: {exc}")
            return

        self.config.settings.smtp.silent_bcc = addresses

        # Show the cleaned list back, so the user sees what was actually stored.
        cleaned = ", ".join(addresses)
        if cleaned != self.silent_bcc_input.text():
            self._loading = True
            try:
                self.silent_bcc_input.setText(cleaned)
            finally:
                self._loading = False
        self._update_silent_bcc_placeholder()
        logger.info(
            f"Silent BCC for '{name}' saved: "
            f"{cleaned or 'none — inherits the global monitoring list'}"
        )
        save_settings(self, self.config)

    def _on_inner_tab_changing(self, new_index: int) -> None:
        """Intercept tab switch away from Settings (index 0) when dirty."""
        if new_index == 0 or not self._dirty:
            return
        i18n = self.i18n
        msg = QMessageBox(self)
        msg.setWindowTitle(i18n.t(K.company.unsaved_changes_title))
        msg.setText(i18n.t(K.company.unsaved_changes_text))
        save_btn   = msg.addButton(i18n.t(K.company.unsaved_save),   QMessageBox.ButtonRole.AcceptRole)
        reset_btn  = msg.addButton(i18n.t(K.company.unsaved_reset),  QMessageBox.ButtonRole.DestructiveRole)
        cancel_btn = msg.addButton(i18n.t(K.company.unsaved_cancel), QMessageBox.ButtonRole.RejectRole)
        msg.setDefaultButton(cancel_btn)
        msg.exec()

        clicked = msg.clickedButton()
        if clicked is save_btn:
            self._save_all_settings()
            self._clear_dirty()
        elif clicked is reset_btn:
            self._load_profile_into_ui(self._selected_profile())
            self._clear_dirty()
        else:
            # Cancel: block the switch — restore to Settings tab without re-triggering
            self._inner_tabs.blockSignals(True)
            self._inner_tabs.setCurrentIndex(0)
            self._inner_tabs.blockSignals(False)

    def _save_all_settings(self) -> str:
        """Save every Settings-page section without showing a success dialog.

        Returns:
            "" when everything was written, otherwise the first failure's
            message. The unsaved-changes prompt ignores it and logs; the Save
            buttons surface it, because a user who pressed Save has to be told
            it did not work.
        """
        name = self._selected_profile()
        settings = self.config.settings
        failure = ""
        title = self.app_title_input.text().strip()
        sender = self._current_sender_dict()
        try:
            self.profile_mgr.save_config(name, title, sender)
        except Exception as e:
            logger.warning(f"Silent save (title/sender) failed: {e}")
            failure = failure or str(e)
        else:
            settings.company.app_title = title
            for key, val in sender.items():
                setattr(settings.contact_forms.sender, key, val)
        smtp = {
            "host":       self.smtp_host_input.text(),
            "port":       self.smtp_port_input.value(),
            "user":       self.smtp_user_input.text(),
            "password":   self.smtp_pass_input.text(),
            "from_email": self.from_email_input.text(),
            "from_name":  self.from_name_input.text(),
            "silent_bcc": normalize_bcc(self.silent_bcc_input.text()),
            **self._imap_fields(),
        }
        campaign = {
            "email_subject": self.email_subject_input.text().strip(),
            "terminlink":    self.terminlink_input.text().strip(),
            "pdf_count":     self._current_pdf_count(),
            "lead_mode":     self._current_lead_mode(),
        }
        try:
            self.profile_mgr.save_smtp(name, smtp, campaign)
        except Exception as e:
            logger.warning(f"Silent save (smtp) failed: {e}")
            failure = failure or str(e)
        else:
            for key, val in smtp.items():
                setattr(settings.smtp, key, val)
            for key, val in campaign.items():
                setattr(settings.campaign, key, val)
            self.smtp_settings_saved.emit(self.get_smtp_config())
            self.lead_mode_changed.emit(campaign["lead_mode"])
        margins = {
            "margin_left_mm":    self.pdf_margin_left_input.value(),
            "margin_right_mm":   self.pdf_margin_right_input.value(),
            "margin_top_p1_mm":  self.pdf_margin_top_p1_input.value(),
            "margin_top_p2_mm":  self.pdf_margin_top_p2_input.value(),
            "margin_bottom_mm":  self.pdf_margin_bottom_input.value(),
            "address_gap_mm":    self.pdf_address_gap_input.value(),
        }
        try:
            self.profile_mgr.save_pdf_margins(name, margins)
        except Exception as e:
            logger.warning(f"Silent save (margins) failed: {e}")
            failure = failure or str(e)
        else:
            for key, val in margins.items():
                setattr(settings.pdf, key, val)
        try:
            phrase = self.ki_intro_profile_input.text().strip()
            self.ki_intro_profile_input.setText(phrase)
            self.profile_mgr.save_ki_intro_phrase(name, phrase)
        except Exception as e:
            logger.warning(f"Silent save (ki intro) failed: {e}")
            failure = failure or str(e)
        if not self.config.save():
            failure = failure or self.i18n.t(K.settings.switch_not_saved)
        return failure

    def _selected_profile(self) -> str:
        """Return the profile this page edits - always the active one.

        Switching the combo switches the ACTIVE profile (``profile_switched``
        -> ``ProfileManager.apply_profile``), so the page can never be editing
        a profile that is not active. Four savers used to re-test that with
        ``if name == get_active_profile()`` before writing the global mirror,
        a condition that can never be false and that implied a distinction the
        app does not have.
        """
        return self.profile_mgr.get_active_profile()

    def _new_profile(self):
        i18n = self.i18n
        name, ok = QInputDialog.getText(
            self, i18n.t(K.company.new_profile),
            i18n.t(K.company.new_profile_name)
        )
        if not ok or not name.strip():
            return
        name = name.strip()
        if name in self.profile_mgr.list_profiles():
            QMessageBox.warning(
                self, i18n.t(K.common.warning),
                i18n.t(K.company.duplicate_name)
            )
            return
        try:
            # Blank: a copy of the active firm sent the new firm's letters on its
            # letterhead and its mails with its login.
            self.profile_mgr.create_profile(name)
            self.profile_list_changed.emit()
        except ValueError as e:
            QMessageBox.warning(self, i18n.t(K.common.warning), str(e))

    def _delete_profile(self):
        i18n = self.i18n
        active = self.profile_mgr.get_active_profile()
        all_profiles = self.profile_mgr.list_profiles()
        deletable = [p for p in all_profiles if p != active]
        if not deletable:
            QMessageBox.information(
                self, i18n.t(K.common.info),
                i18n.t(K.company.no_deletable_profiles)
            )
            return
        name, ok = QInputDialog.getItem(
            self, i18n.t(K.company.delete_profile),
            i18n.t(K.company.select_profile_to_delete),
            deletable, 0, False
        )
        if not ok or not name:
            return
        reply = QMessageBox.question(
            self, i18n.t(K.company.delete_profile),
            f"{i18n.t(K.company.delete_confirm)}\n\n«{name}»?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            self.profile_mgr.delete_profile(name)
            self.profile_list_changed.emit()
        except ValueError as e:
            QMessageBox.warning(self, i18n.t(K.common.warning), str(e))

    def _rename_profile(self):
        """Rename the currently active profile."""
        i18n = self.i18n
        old_name = self.profile_mgr.get_active_profile()
        new_name, ok = QInputDialog.getText(
            self, i18n.t(K.company.rename_profile),
            i18n.t(K.company.rename_profile_name),
            text=old_name,
        )
        if not ok or not new_name.strip() or new_name.strip() == old_name:
            return
        new_name = new_name.strip()
        if new_name in self.profile_mgr.list_profiles():
            QMessageBox.warning(
                self, i18n.t(K.common.warning),
                i18n.t(K.company.duplicate_name)
            )
            return
        try:
            self.profile_mgr.rename_profile(old_name, new_name)
            self.profile_renamed.emit(old_name, new_name)
            self.profile_list_changed.emit()
        except ValueError as e:
            QMessageBox.warning(self, i18n.t(K.common.warning), str(e))

    # =========================================================================
    # PROFILE EXCEL EXPORT / IMPORT
    # =========================================================================

    def _export_profiles_excel(self):
        """Export all profiles' flat settings to an .xlsx chosen by the user."""
        i18n = self.i18n
        path, _ = QFileDialog.getSaveFileName(
            self, i18n.t(K.company.export_profiles),
            'lcp_profiles.xlsx',
            i18n.t(K.company.profiles_excel_filter),
        )
        if not path:
            return
        try:
            from shared import ses_identities
            from shared.profile_excel import export_profiles_to_xlsx

            # Cache only. This runs on the GUI thread, so it must not reach
            # AWS; an un-refreshed SES column exports empty and the Anleitung
            # sheet says how to fill it.
            count = export_profiles_to_xlsx(
                self.profile_mgr, path,
                ses_index=ses_identities.cached_index(
                    delivery_credentials(self.config).get("aws_region", "")
                ),
            )
        except Exception as e:
            logger.error(f"Profile export failed: {e}", exc_info=True)
            QMessageBox.critical(self, i18n.t(K.common.error), str(e))
            return
        QMessageBox.information(
            self, i18n.t(K.common.success),
            i18n.t(K.company.export_profiles_done).format(count=count, path=path),
        )

    def _import_profiles_excel(self):
        """Import profile settings from an .xlsx and show a result report."""
        i18n = self.i18n
        path, _ = QFileDialog.getOpenFileName(
            self, i18n.t(K.company.import_profiles),
            '',
            i18n.t(K.company.profiles_excel_filter),
        )
        if not path:
            return
        try:
            from shared.profile_excel import (
                import_profiles_from_xlsx,
                list_unknown_profiles,
            )
            # Rows with unknown profile names can create new profiles — but
            # only after explicit confirmation, so a typo in an existing name
            # cannot silently spawn a junk profile.
            create_missing = False
            unknown = list_unknown_profiles(self.profile_mgr, path)
            if unknown:
                shown = '\n'.join(unknown[:15]) + ('\n…' if len(unknown) > 15 else '')
                choice = QMessageBox.question(
                    self,
                    i18n.t(K.company.import_profiles_create_title),
                    i18n.t(K.company.import_profiles_create_question).format(count=len(unknown), names=shown),
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.No
                    | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Yes,
                )
                if choice == QMessageBox.StandardButton.Cancel:
                    return
                create_missing = choice == QMessageBox.StandardButton.Yes

            report = import_profiles_from_xlsx(
                self.profile_mgr, path, create_missing=create_missing
            )
        except Exception as e:
            logger.error(f"Profile import failed: {e}", exc_info=True)
            QMessageBox.critical(self, i18n.t(K.common.error), str(e))
            return

        if report.created:
            self.profile_list_changed.emit()

        # If the active profile changed, push its new values into the live
        # global config and reload the form fields shown in this tab.
        active = self.profile_mgr.get_active_profile()
        if active in report.updated:
            self.profile_mgr.apply_profile(active)
            self.refresh_for_profile()
            # Template path columns may have replaced files on disk —
            # re-fill the editors so they don't show stale content.
            self.load_all_templates()
            self.smtp_settings_saved.emit(self.get_smtp_config())

        lines = [
            i18n.t(K.company.import_profiles_updated).format(count=len(report.updated)),
            i18n.t(K.company.import_profiles_unchanged).format(count=len(report.unchanged)),
        ]
        if report.created:
            lines.insert(0, i18n.t(K.company.import_profiles_created).format(count=len(report.created), names=', '.join(report.created)))
        if report.skipped_unknown:
            lines.append(
                i18n.t(K.company.import_profiles_skipped).format(names=', '.join(report.skipped_unknown))
            )
        if report.warnings:
            lines.append('')
            lines.append(i18n.t(K.company.import_profiles_warnings))
            lines.extend(f'⚠️ {w}' for w in report.warnings)
        if report.errors:
            lines.append('')
            lines.append(i18n.t(K.company.import_profiles_errors))
            lines.extend(f'❌ {e}' for e in report.errors)

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning if (report.errors or report.warnings)
                    else QMessageBox.Icon.Information)
        box.setWindowTitle(i18n.t(K.company.import_profiles_report))
        box.setText('\n'.join(lines))
        box.exec()

    # =========================================================================
    # SAVE HANDLERS
    # =========================================================================

    def _save_settings_page(self) -> None:
        """Persist everything the Settings page tracks, then report once.

        The page carries ONE dirty flag but five Save buttons. A button that
        saved only its own group and then cleared that flag threw away every
        other group's unsaved edit with no prompt - edit the SMTP host, press
        Save under the app title, and the host silently reverted on the next
        load. So every button saves the page.
        """
        i18n = self.i18n
        error = self._save_all_settings()
        if error:
            QMessageBox.critical(
                self, i18n.t(K.common.error),
                f"❌ {i18n.t(K.settings.save_failed)}:\n\n{error}",
            )
            return
        self._clear_dirty()
        QMessageBox.information(
            self, i18n.t(K.common.success),
            f"✅ {i18n.t(K.settings.settings_saved)}",
        )

    def _browse_blank_pdf(self, page_num: int) -> None:
        """Open file dialog to select a blank PDF template for the given page number."""
        i18n = self.i18n
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            i18n.t(K.company.pdf_blank_browse),
            "",
            "PDF Files (*.pdf);;All Files (*)",
        )
        if not file_path:
            return
        name = self._selected_profile()
        try:
            self.profile_mgr.save_blank_pdf(name, file_path, page_num)
            label = self.pdf_blank1_filename if page_num == 1 else self.pdf_blank2_filename
            label.setText(file_path.split("/")[-1].split("\\")[-1])
            QMessageBox.information(
                self, i18n.t(K.common.success),
                f"✅ {i18n.t(K.company.pdf_blank_saved)}",
            )
        except Exception as e:
            QMessageBox.critical(self, i18n.t(K.common.error), f"❌ {str(e)}")

    def _refresh_ki_intro_placeholder(self) -> None:
        """Show the global phrase as the per-profile field's placeholder.

        An empty field means "follow the global setting", so the field has to
        say which phrase that currently is - otherwise empty reads as "no
        opening at all".
        """
        show_inherited(
            self.ki_intro_profile_input, KI_INTRO_PHRASE, self.config,
            key=K.company.ki_intro_profile_ph,
        )

    # =========================================================================
    # SMTP
    # =========================================================================

    def _test_smtp(self):
        """Connect, authenticate, and probe whether the sender is accepted.

        The probe runs through ``shared.smtp_sender.verify_sender``, which
        issues MAIL FROM *and* RCPT TO before rolling the transaction back.
        This dialog used to stop at MAIL FROM and call that "sender accepted",
        but Postfix defers sender restrictions to the recipient stage by
        default, so a relay that refuses the address still answers MAIL FROM
        with 250. The customer got a green tick here while every mail of the
        campaign was rejected with "Sender address rejected: not owned by
        user".

        This button always probes SMTP, even while Amazon SES is the selected
        delivery backend. Under SES these credentials stop being used for
        sending but keep being the reply mailbox (``shared.reply_mailbox``,
        rung 3), and nothing on the send path validates them any more — so
        this is their only live check. The SES side has its own button on
        Settings ▸ Delivery.
        """
        # Snapshot before queueing: the user may keep typing while it runs.
        config = self.get_smtp_config()
        config["backend"] = BACKEND_SMTP
        user = self.smtp_user_input.text().strip()
        from_email = self.from_email_input.text().strip()
        self._start_probe(
            self.test_smtp_btn,
            lambda: probe_smtp(config),
            lambda result: self._show_smtp_result(result, user, from_email),
        )

    def _show_smtp_result(self, result, user: str, from_email: str) -> None:
        """[AsyncRunner] Report what the SMTP probe found."""
        i18n = self.i18n
        if not result.ok and not result.sender_rejected:
            QMessageBox.critical(
                self, i18n.t(K.common.error),
                f"❌ {i18n.t(K.settings.connection_failed)}:\n\n{result.error}",
            )
            return
        sender_ok, sender_err = result.ok, result.error

        # ── Report result ────────────────────────────────────────────────────
        if sender_ok:
            body = i18n.t(K.settings.smtp_test_ok)
            if from_email:
                body += "\n" + i18n.t(K.settings.smtp_sender_ok).format(email=from_email)
            QMessageBox.information(self, i18n.t(K.common.success), f"✅ {body}")
        else:
            body = (
                i18n.t(K.settings.smtp_test_ok)
                + "\n\n⚠️ "
                + i18n.t(K.settings.smtp_sender_rejected).format(email=from_email, user=user, err=sender_err)
            )
            QMessageBox.warning(self, i18n.t(K.settings.smtp_sender_warning), body)

    def _preview_pdf_margins(self) -> None:
        """Open the PDF preview dialog (or bring it to front) and generate a preview."""
        from ui.pdf_preview_dialog import PDFPreviewDialog
        if self._preview_dialog is None or not self._preview_dialog.isVisible():
            self._preview_dialog = PDFPreviewDialog(parent=self)
            self._preview_dialog.set_variants([
                self.i18n.t(K.company.pdf_preview_letter1),
                self.i18n.t(K.company.pdf_preview_letter2),
            ])
            # Re-render with the newly selected letter when the user toggles.
            self._preview_dialog.variant_changed.connect(
                lambda _idx: self._regenerate_preview()
            )
            self._preview_dialog.show()
        else:
            self._preview_dialog.raise_()
        self._regenerate_preview()

    def _regenerate_preview(self) -> None:
        """Generate a preview PDF with the current UI margin values and push it to the dialog."""
        if self._preview_dialog is None or not self._preview_dialog.isVisible():
            return
        import tempfile
        import os
        from workers.pdf_generator import PDFConfig, PDFGenerator

        _MM = 2.8346
        config = PDFConfig(app_config=self.config)
        config.margin_left  = self.pdf_margin_left_input.value() * _MM
        config.margin_right = self.pdf_margin_right_input.value() * _MM
        config.margin_top               = self.pdf_margin_top_p1_input.value() * _MM
        config.margin_top_p2            = self.pdf_margin_top_p2_input.value() * _MM
        config.margin_bottom            = self.pdf_margin_bottom_input.value() * _MM
        config.address_block_gap        = self.pdf_address_gap_input.value() * _MM

        gen = PDFGenerator(config=config)
        company_data = {
            "firma": "Muster GmbH", "anrede": "Herr",
            "vorname": "Max", "nachname": "Mustermann",
            "strasse": "Musterstraße 1", "plz": "10115", "ort": "Berlin",
            "website": "www.muster.de", "email": "info@muster.de", "telefon": "",
            "anrede_line": "Sehr geehrter Herr Mustermann,",
        }

        # Render the letter matching the dialog's variant toggle
        # (0 → letter_1, 1 → letter_2). Falls back to _PREVIEW_LOREM.
        variant = getattr(self._preview_dialog, "current_variant", 0)
        template_key = "letter_2" if variant == 1 else "letter_1"
        body = self._load_letter_preview_body(template_key)

        tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        tmp.close()
        try:
            gen.generate_single_letter(company_data, body, tmp.name)
            self._preview_dialog.update_pdf(tmp.name)
        except Exception as e:
            QMessageBox.critical(self, self.i18n.t(K.common.error), str(e))
        finally:
            os.unlink(tmp.name)

    def _ki_preview_text(self) -> str:
        """Return the sample paragraph shown where {ki_url_text} sits.

        Built from the configured opening phrase so the preview matches what
        the AI will actually write. The continuation follows German word
        order: a phrase ending in "dass" opens a subordinate clause (verb
        last), anything else a main clause (verb second).
        """
        phrase = KI_INTRO_PHRASE.resolve(
            profile={"ki_intro_phrase": self.ki_intro_profile_input.text()},
            config=self.config.settings,
        ).strip()
        if phrase.rstrip(",").lower().endswith("dass"):
            body = (
                " Ihr Unternehmen seit vielen Jahren Kunden in der Region "
                "betreut und dabei auf eigene Fertigung setzt."
            )
        else:
            body = (
                " betreut Ihr Unternehmen seit vielen Jahren Kunden in der "
                "Region und setzt dabei auf eigene Fertigung."
            )
        return f"[KI-Text] {phrase}{body}"

    def _load_letter_preview_body(self, template_key: str = "letter_1") -> str:
        """Return a letter template's text with placeholders filled for preview.

        Reads from the live editor if open, otherwise from the profile file.
        Falls back to _PREVIEW_LOREM when no template is available.

        Args:
            template_key: Which letter template to load ("letter_1" or "letter_2").
        """
        import re
        import datetime

        # Prefer the live editor content (unsaved edits visible immediately)
        editor = self.editors.get(template_key)
        if editor and editor.toPlainText().strip():
            raw = editor.toPlainText()
        else:
            # Read from the profile file
            profile = self._selected_profile()
            raw = (
                self.profile_mgr._store.read_text(profile, f"{template_key}.txt")
                if profile else ""
            )

        if not raw.strip():
            today = datetime.date.today().strftime("%d.%m.%Y")
            return f"{today}\n\n{_PREVIEW_LOREM}"

        # Replace {ki_url_text} with a visible sample paragraph that opens
        # with the configured phrase, so the preview shows real wording.
        sample = self._ki_preview_text()
        raw = re.sub(r"\{ki_url_text\}", lambda _m: sample, raw)

        # Replace remaining simple {tag} placeholders that have known preview values
        preview_values = {
            "datum_schreiben_1": datetime.date.today().strftime("%d.%m.%Y"),
            "datum_schreiben_2": (
                datetime.date.today() + datetime.timedelta(days=7)
            ).strftime("%d.%m.%Y"),
            "anrede_line": "Sehr geehrter Herr Mustermann,",
            "anrede_short": "Herr Mustermann",
            "terminlink": "https://calendly.com/preview",
        }
        for key, val in preview_values.items():
            raw = raw.replace(f"{{{key}}}", val)

        return raw

    def _update_silent_bcc_placeholder(self) -> None:
        """Show the inherited global Silent BCC as placeholder when the firm has none.

        An empty field would otherwise look like "no monitoring copy at all",
        while the send path actually falls back to ``monitoring.silent_bcc``.
        """
        show_inherited(
            self.silent_bcc_input, SILENT_BCC, self.config,
            key=K.company.silent_bcc_inherited,
            empty_key=K.settings.silent_bcc_ph,
            format_value=", ".join,
        )

    def _update_imap_placeholders(self) -> None:
        """Show the inherited app-wide reply mailbox as placeholder.

        Empty IMAP fields mean "use the app-wide reply mailbox" as soon as one
        is configured in Settings, and only "same account as SMTP" when none
        is. The password box never shows a value, only where it comes from.

        Read straight from the ``mail`` section rather than through a scoped
        setting: the mailbox is resolved as one unit by
        ``shared.reply_mailbox``, and three per-key declarations existed only to
        feed these three placeholders.
        """
        app_user = self.config.settings.mail.imap_user.strip()
        app_host = self.config.settings.mail.imap_host.strip()
        same_as_smtp = self.i18n.t(K.settings.imap_same_as_smtp)

        def _placeholder(field, inherited: str) -> None:
            field.setPlaceholderText(
                self.i18n.t(K.company.imap_inherited).replace(
                    "{value}", inherited)
                if inherited else same_as_smtp
            )

        _placeholder(self.imap_user_input, app_user)
        _placeholder(self.imap_host_input, app_host)
        self.imap_pass_input.setPlaceholderText(
            self.i18n.t(K.company.imap_pw_inherited)
            if app_user else same_as_smtp
        )

    def get_smtp_config(self) -> dict:
        """The send config for this firm, as currently typed in.

        Carries no reply-mailbox keys: reading replies is a different question
        with a different answer, see :meth:`current_mailbox`. Merging the two
        into one dict is what let two buttons on the Followup tab reach
        different mailboxes.

        The app-wide delivery backend and its AWS credentials are included,
        because this dict is what MainWindow hands to the manual-followup
        worker — without them a followup would go over SMTP while the
        campaigns go over SES.
        """
        silent_bcc = normalize_bcc(self.silent_bcc_input.text())
        return {
            'smtp_host':     self.smtp_host_input.text(),
            'smtp_port':     self.smtp_port_input.value(),
            'smtp_user':     self.smtp_user_input.text(),
            'smtp_password': self.smtp_pass_input.text(),
            'from_email':    self.from_email_input.text(),
            'from_name':     self.from_name_input.text(),
            'silent_bcc':    silent_bcc,
            'backend':       MAIL_BACKEND.resolve(config=self.config.settings),
            **delivery_credentials(self.config),
        }

    def current_profile_smtp(self) -> dict:
        """The profile's ``smtp`` section AS TYPED, for resolving the mailbox.

        The profile shape, not the worker shape: ``shared.reply_mailbox`` takes
        a profile and the app config, so the unsaved edits in these boxes are
        what the hint and the Test button judge.
        """
        return {
            "host":     self.smtp_host_input.text().strip(),
            "port":     self.smtp_port_input.value(),
            "user":     self.smtp_user_input.text().strip(),
            "password": self.smtp_pass_input.text(),
            "from_email": self.from_email_input.text().strip(),
            "imap_port": self.config.settings.smtp.imap_port,
            **self._imap_fields(),
        }

    def _start_probe(self, button, work, show) -> None:
        """Run *work* off the GUI thread and hand its result to *show*.

        Thin wrapper over :func:`ui.widgets.async_probe.start_probe`, shared
        with Settings ▸ Delivery so the two probe buttons cannot drift apart.
        """
        start_probe(self, button, work, show, self._probes)

    def current_mailbox(self):
        """The mailbox a reply check would open for the values as typed."""
        from shared.reply_mailbox import resolve_for_profile

        return resolve_for_profile({"smtp": self.current_profile_smtp()}, self.config)

    def _paint_delivery_state(self) -> None:
        """Repaint everything on this tab that depends on the active backend.

        Called from :meth:`retranslate` and from
        ``MainWindow.on_delivery_backend_saved``. It used to live inline in
        ``retranslate`` only, which meant flipping SMTP↔SES in Settings left
        this tab showing the old state until a restart or a language change —
        and the note it paints is the one telling the user not to clear the
        credentials SES no longer sends with.
        """
        i18n = self.i18n
        is_ses = self._ses_is_active()
        self.smtp_backend_note.setVisible(is_ses)
        self.smtp_backend_note.setText(
            i18n.t(K.company.smtp_only_for_replies)
            if is_ses else ''
        )
        self._update_ses_hint()
        self._populate_domains()

    def _verified_domains(self) -> list:
        """The domains Amazon SES is set up for, from the cached snapshot.

        Domains, not addresses, because that is what SES actually verifies: an
        identity covers every mailbox on it, so there is no list of "allowed
        senders" to show — only a list of domains any mailbox of which works.

        Returns:
            Verified domain identities, sorted. Empty when nothing has been
            looked up yet.
        """
        from shared import ses_identities

        index = ses_identities.cached_index(
            delivery_credentials(self.config).get("aws_region", "")
        )
        return list(index.domains()) if index is not None else []

    def _populate_domains(self) -> None:
        """Refill the domain picker from the cached SES snapshot."""
        combo = self.ses_domain_combo
        combo.blockSignals(True)
        combo.clear()
        domains = self._verified_domains()
        combo.addItem(
            self.i18n.t(K.company.ses_domain_ph)
            if domains else
            self.i18n.t(K.company.ses_domain_none),
            None,
        )
        for domain in domains:
            combo.addItem(f"@{domain}", domain)
        combo.setCurrentIndex(0)
        combo.setEnabled(bool(domains))
        combo.blockSignals(False)

    def _apply_domain(self, index: int) -> None:
        """[Signal: activated] Put the picked domain behind the mailbox name.

        Keeps whatever is already typed in front of the ``@`` — the point of
        the list is to get the domain right, not to replace the person. With
        nothing typed yet it leaves the caret before the ``@`` so the mailbox
        name can be filled in straight away.

        ``activated`` rather than ``currentIndexChanged``: the latter also
        fires when the list is rebuilt, which would rewrite the profile's From
        address every time the snapshot refreshed.
        """
        domain = self.ses_domain_combo.itemData(index)
        if not domain:
            return
        local = self.from_email_input.text().strip().split("@", 1)[0].strip()
        self.from_email_input.setText(f"{local}@{domain}")
        self.from_email_input.setFocus()
        if not local:
            self.from_email_input.setCursorPosition(0)
        self.ses_domain_combo.setCurrentIndex(0)

    def _update_ses_hint(self) -> None:
        """Say whether Amazon SES would accept the From address as typed.

        Visibility is the verdict, as with :meth:`_update_imap_hint`: silent
        means nothing to report. Silent therefore also covers "we do not know"
        — SES not being the backend, no credentials, or nothing looked up yet —
        because a warning the app cannot stand behind is worse than none.

        Reads the cached snapshot only. No AWS call is made from the GUI
        thread; the Profile Manager is what fetches it, and this tab picks the
        same snapshot up.
        """
        from shared import ses_identities

        if not self._ses_is_active():
            self.ses_status_label.setVisible(False)
            return

        index = ses_identities.cached_index(
            delivery_credentials(self.config).get("aws_region", "")
        )
        if index is None:
            self.ses_status_label.setVisible(False)
            return

        address = self.from_email_input.text().strip()
        status, identity = index.resolve(address)
        if status in (ses_identities.STATUS_VERIFIED,
                      ses_identities.STATUS_NO_SENDER):
            self.ses_status_label.setVisible(False)
            return

        i18n = self.i18n
        if status == ses_identities.STATUS_PENDING:
            text = i18n.t(K.company.ses_pending).replace("{identity}", identity or address)
        elif status == ses_identities.STATUS_DISABLED:
            text = i18n.t(K.company.ses_disabled).replace("{identity}", identity or address)
        else:
            text = i18n.t(K.company.ses_absent).replace("{domain}", address.rsplit("@", 1)[-1]
                      ).replace("{region}", index.region or "?")

        self.ses_status_label.setText(text)
        self.ses_status_label.setToolTip(
            i18n.t(K.company.ses_hint_tip)
        )
        self.ses_status_label.setVisible(True)

    def _ses_is_active(self) -> bool:
        """True when Amazon SES is the delivery backend right now."""
        return MAIL_BACKEND.resolve(config=self.config.settings) == BACKEND_SES

    def _update_imap_hint(self) -> None:
        """Show whether followups of this firm could run (reply mailbox set up)."""
        from shared.reply_mailbox import mailbox_problem

        problem = mailbox_problem({"smtp": self.current_profile_smtp()}, self.config)
        if problem:
            self.imap_status_label.setText(f"⚠ {self.i18n.t(K.settings.imap_hint_missing)}")
            self.imap_status_label.setToolTip(problem)
        self.imap_status_label.setVisible(bool(problem))

    def _imap_fields(self) -> dict:
        """IMAP overrides as typed; empty strings mean "same as SMTP"."""
        return {
            'imap_host':     self.imap_host_input.text().strip(),
            'imap_user':     self.imap_user_input.text().strip(),
            'imap_password': self.imap_pass_input.text(),
        }

    def _test_imap(self) -> None:
        """Log in to the reply mailbox and say which mailbox that is.

        Runs off the GUI thread: the probe logs in and then selects every
        folder in turn, which used to freeze the window for the whole of it.
        """
        account = self.current_mailbox()
        self._start_probe(
            self.test_imap_btn,
            lambda: probe_imap(account),
            lambda result: self._show_imap_result(result, account),
        )

    def _show_imap_result(self, result, account) -> None:
        """[AsyncRunner] Report what the IMAP probe found."""
        i18n = self.i18n
        if not result.ok:
            QMessageBox.critical(
                self, i18n.t(K.common.error),
                i18n.t(K.settings.imap_test_failed, error=result.error),
            )
            return
        info = result.info
        body = i18n.t(
            K.settings.imap_test_ok,
            user=account.user,
            host=account.host,
            folders=len(info["folders"]),
            count=info["inbox_count"],
        )
        # An empty mailbox is worth saying out loud, but it is no longer a
        # verdict: this customer's mailbox is emptied by whoever reads it, so
        # "no message in any folder" means either nobody has written yet or the
        # mail has already been taken off the server. The second case matters,
        # because a reply removed before the next scan cannot be found at all.
        if info.get("total", 1) == 0:
            body += "\n\n" + i18n.t(K.settings.imap_test_empty, user=account.user)
            QMessageBox.warning(self, i18n.t(K.common.warning), body)
        else:
            QMessageBox.information(self, i18n.t(K.common.success), f"✅ {body}")

    # =========================================================================
    # LOCK / UNLOCK
    # =========================================================================

    def set_locked(self, blocked: bool):
        self.smtp_group.setEnabled(not blocked)

    # =========================================================================
    # TRANSLATIONS
    # =========================================================================

    def retranslate(self):
        i18n = self.i18n

        # Inner tab labels. Escape '&' as '&&' so Qt does not treat it as a
        # mnemonic accelerator (e.g. "E-Mail & Briefe" otherwise underlines the
        # space and renders as "E-Mail_Briefe").
        self._inner_tabs.setTabText(0, i18n.t(K.company.tab_settings).replace('&', '&&'))
        self._inner_tabs.setTabText(1, i18n.t(K.company.tab_email_letters).replace('&', '&&'))
        self._inner_tabs.setTabText(2, i18n.t(K.company.tab_contact_forms).replace('&', '&&'))
        self._inner_tabs.setTabText(
            3,
            i18n.t(K.company.tab_address).replace('&', '&&'),
        )

        # Profile bar
        self.profile_bar_label.setText(f"{i18n.t(K.company.profile)}:")
        self.manage_profiles_btn.setText(
            f"📋 {i18n.t(K.company.manage_profiles)}"
        )
        self.new_profile_btn.setText(f"➕ {i18n.t(K.company.new_profile)}")
        self.rename_profile_btn.setText(f"✏️ {i18n.t(K.company.rename_profile)}")
        self.delete_profile_btn.setText(f"🗑 {i18n.t(K.company.delete_profile)}")
        self.export_profiles_btn.setText(
            f"📤 {i18n.t(K.company.export_profiles)}"
        )
        self.import_profiles_btn.setText(
            f"📥 {i18n.t(K.company.import_profiles)}"
        )

        # App title
        self.title_group.setTitle(f"🔤 {i18n.t(K.company.app_title_group)}")
        self.app_title_label.setText(f"{i18n.t(K.company.app_title_label)}:")

        # PDF blank template
        self.pdf_blank_group.setTitle(f"📄 {i18n.t(K.company.pdf_blank_section)}")
        self.pdf_blank1_label.setText(f"{i18n.t(K.company.pdf_blank_page1_label)} ")
        self.pdf_blank2_label.setText(f"{i18n.t(K.company.pdf_blank_page2_label)} ")
        self.browse_blank1_btn.setText(f"📁 {i18n.t(K.company.pdf_blank_browse)}")
        self.browse_blank2_btn.setText(f"📁 {i18n.t(K.company.pdf_blank_browse)}")
        self.pdf_count_label.setText(f"{i18n.t(K.company.pdf_count_label)}:")
        self.pdf_count_combo.setItemText(0, i18n.t(K.campaign.pdf_count_none))
        self.pdf_count_combo.setItemText(1, i18n.t(K.campaign.pdf_count_one))
        self.pdf_count_combo.setItemText(2, i18n.t(K.campaign.pdf_count_two))

        # Lead mode
        self.lead_mode_group.setTitle(
            f"🎯 {i18n.t(K.company.lead_mode_section)}"
        )
        self.lead_mode_label.setText(
            f"{i18n.t(K.company.lead_mode_label)}:"
        )
        self.lead_mode_combo.setItemText(0, i18n.t(K.company.lead_mode_website))
        self.lead_mode_combo.setItemText(1, i18n.t(K.company.lead_mode_email_only))
        self._update_lead_mode_hint()
        self._refresh_ki_banner()

        # Email attachments
        self.attachments_group.setTitle(f"📎 {i18n.t(K.company.attachments_section)}")
        self.attachments_hint.setText(i18n.t(K.company.attachments_hint))
        self.add_attachment_btn.setText(f"➕ {i18n.t(K.company.attachment_add)}")
        self.remove_attachment_btn.setText(f"🗑 {i18n.t(K.company.attachment_remove)}")

        # PDF margins
        self.pdf_margins_group.setTitle(f"📏 {i18n.t(K.company.pdf_margins_section)}")
        self.pdf_margin_left_label.setText(f"{i18n.t(K.company.pdf_margin_left)}:")
        self.pdf_margin_right_label.setText(f"{i18n.t(K.company.pdf_margin_right)}:")
        self.pdf_margin_top_p1_label.setText(f"{i18n.t(K.company.pdf_margin_top_p1)}:")
        self.pdf_margin_top_p2_label.setText(f"{i18n.t(K.company.pdf_margin_top_p2)}:")
        self.pdf_margin_bottom_label.setText(f"{i18n.t(K.company.pdf_margin_bottom)}:")
        self.pdf_address_gap_label.setText(f"{i18n.t(K.company.pdf_address_gap)}:")
        self.preview_margins_btn.setText(f"👁 {i18n.t(K.company.pdf_preview)}")

        # SMTP
        self.sending_group.setTitle(
            f"📤 {i18n.t(K.company.sending_group)}"
        )
        self.ses_domain_label.setText(
            f"{i18n.t(K.company.ses_domain)}:"
        )
        self.ses_domain_combo.setToolTip(
            i18n.t(K.company.ses_domain_tip)
        )
        self.campaign_text_group.setTitle(
            f"✉️ {i18n.t(K.company.campaign_text_group)}"
        )
        self.imap_group.setTitle(
            f"📬 {i18n.t(K.company.imap_group)}"
        )
        self.smtp_group.setTitle(
            f"📧 {i18n.t(K.company.smtp_group_legacy)}"
        )
        self.smtp_host_label.setText(f"{i18n.t(K.settings.smtp_host)}:")
        self.smtp_port_label.setText(f"{i18n.t(K.settings.smtp_port)}:")
        self.smtp_user_label.setText(f"{i18n.t(K.settings.smtp_user)}:")
        self.smtp_pass_label.setText(f"{i18n.t(K.settings.smtp_password)}:")
        self.from_email_label.setText(f"{i18n.t(K.settings.from_email)}:")
        self.from_name_label.setText(f"{i18n.t(K.settings.from_name)}:")
        self.silent_bcc_label.setText(f"{i18n.t(K.settings.silent_bcc_label)}:")
        self._update_silent_bcc_placeholder()
        self.imap_host_label.setText(f"{i18n.t(K.settings.imap_host)}:")
        self.imap_user_label.setText(f"{i18n.t(K.settings.imap_user)}:")
        self.imap_pass_label.setText(f"{i18n.t(K.settings.imap_password)}:")
        for _imap_w in (self.imap_host_input, self.imap_user_input, self.imap_pass_input):
            _imap_w.setToolTip(i18n.t(K.settings.imap_tip))
        self._update_imap_placeholders()
        self.test_imap_btn.setText(f"🔍 {i18n.t(K.settings.test_imap)}")
        self._update_imap_hint()
        self.email_subject_label.setText(f"{i18n.t(K.settings.email_subject)}:")
        self.terminlink_label.setText(f"{i18n.t(K.settings.terminlink)}:")
        self.test_smtp_btn.setText(f"🔍 {i18n.t(K.settings.test_connection)}")
        self._paint_delivery_state()
        self.smtp_plaintext_warn.setText(
            i18n.t(K.settings.plaintext_credentials_warn)
        )

        # Sender
        self.sender_group.setTitle(f"📝 {i18n.t(K.company.sender_info)}")
        self.sender_name_label.setText(f"{i18n.t(K.company.sender_name)}:")
        self.sender_email_label.setText(f"{i18n.t(K.company.sender_email)}:")
        self.sender_phone_label.setText(f"{i18n.t(K.company.sender_phone)}:")
        self.sender_company_label.setText(f"{i18n.t(K.company.sender_company)}:")
        self.sender_website_label.setText(f"{i18n.t(K.company.sender_website)}:")

        # The one global block on an otherwise per-profile tab - keys,
        # model and opening phrase all live in config.json, so the title
        # has to say so or it reads as a per-profile setting.
        self.save_settings_btn.setText(f"💾 {i18n.t(K.common.save)}")
        self._refresh_dirty_label()
        # KI-Text opening, per profile
        self.ki_intro_profile_group.setTitle(
            f"✍️ {i18n.t(K.company.ki_intro_profile_group)}"
        )
        self.ki_intro_profile_hint.setText(
            i18n.t(K.company.ki_intro_profile_hint)
        )
        self.ki_intro_profile_clear_btn.setText(
            i18n.t(K.company.ki_intro_profile_clear)
        )
        self._refresh_ki_intro_placeholder()

        # Signature
        self.signature_group.setTitle(
            f"✍️ {i18n.t(K.signature.group_title)}"
        )
        self.signature_info_label.setText(
            i18n.t(K.signature.group_info)
        )
        self.edit_signature_btn.setText(
            f"✍️ {i18n.t(K.signature.edit_btn)}"
        )
        self._refresh_signature_status()

    # =========================================================================
    # SIGNATURE
    # =========================================================================

    def _refresh_signature_status(self) -> None:
        """Update the signature status label for the currently selected profile."""
        name = self._selected_profile()
        html = self.profile_mgr.get_signature(name)
        img_count = len(self.profile_mgr.list_signature_images(name))
        if html.strip():
            img_str = (
                f", {img_count} {self.i18n.t(K.signature.images_count)}"
                if img_count else ""
            )
            self.signature_status_label.setText(
                f"✅ {self.i18n.t(K.signature.status_set)}"
                f"{img_str}"
            )
            self.signature_status_label.setStyleSheet(
                f"color: {ThemeManager.instance().color('accent_green')}; font-size: 11px;"
            )
        else:
            self.signature_status_label.setText(
                self.i18n.t(K.signature.status_empty)
            )
            self.signature_status_label.setStyleSheet("color: #888; font-size: 11px;")

    def _open_signature_editor(self) -> None:
        """Open the SignatureEditorDialog for the selected profile."""
        from ui.signature_editor_dialog import SignatureEditorDialog

        name = self._selected_profile()
        data = self.profile_mgr.load_profile_for_display(name)
        dlg = SignatureEditorDialog(
            profile_name=name,
            profile_manager=self.profile_mgr,
            profile_data=data,
            parent=self,
        )
        dlg.saved.connect(lambda _: self._refresh_signature_status())
        dlg.exec()

    # =========================================================================
    # HELPERS
    # =========================================================================

    def _current_sender_dict(self) -> dict:
        return {
            "name":    self.sender_name_input.text(),
            "email":   self.sender_email_input.text(),
            "phone":   self.sender_phone_input.text(),
            "company": self.sender_company_input.text(),
            "website": self.sender_website_input.text(),
        }

    # =========================================================================
    # TEMPLATE MANAGEMENT
    # =========================================================================

    _EMAIL_TEMPLATE_NAMES = {
        'email_1': '📧 Email 1',
        'email_2': '📧 Email 2',
        'letter_1': '📄 Letter 1',
        'letter_2': '📄 Letter 2',
    }
    _FORM_TEMPLATE_NAMES = {
        'contact_max': '📝 Contact Form',
    }
    _ADDRESS_TEMPLATE_NAMES = {
        'address': '✉️ Address Block',
    }
    _EMAIL_PLACEHOLDER_REF = (
        "💡 {anrede_short}, {anrede_line}, {firma}, {ceo_name}, "
        "{strasse}, {plz}, {ort}, {datum_schreiben_1}, {datum_schreiben_2}, {terminlink}"
    )
    _FORM_PLACEHOLDER_REF = (
        "💡 {firma}, {ceo_name}, {anrede_short}, {anrede_line}, "
        "{strasse}, {plz}, {ort}, {phone}, {website}"
    )
    _ADDRESS_PLACEHOLDER_REF = (
        "💡 {firma}, {ceo_gender}, {ceo_name}, {strasse}, {plz}, {ort}"
    )

    # Formatting markup buttons for the editor toolbar.
    # Tuple: (label key, tooltip key, glyph, open_tag, close_tag).
    # Empty close_tag = plain insert.
    # Mirrors the tags rendered by shared/smtp_sender.markdown_to_html (email)
    # and workers/pdf_generator (PDF). Email & PDF only — NOT contact forms,
    # whose body is sent as raw text and would show these tags literally.
    _FORMAT_BUTTONS: tuple[tuple[str, str, str, str, str], ...] = (
        (K.templates.toolbar_bold, K.templates.toolbar_bold_tip, 'B', '**', '**'),
        (K.templates.toolbar_right, K.templates.toolbar_right_tip, '➡', '{right}', '{/right}'),
        (K.templates.toolbar_center, K.templates.toolbar_center_tip, '↔', '{center}', '{/center}'),
        (K.templates.toolbar_left, K.templates.toolbar_left_tip, '⬅', '{left}', '{/left}'),
        (K.templates.toolbar_blue, K.templates.toolbar_blue_tip, '🔵', '{blue}', '{/blue}'),
        (K.templates.toolbar_br, K.templates.toolbar_br_tip, '↵', '{br}', ''),
        (K.templates.toolbar_blank, K.templates.toolbar_blank_tip, '␣', '{blank:1.0}', ''),
    )
    # Placeholders offered in the "Insert field" dropdown, in display order.
    _EMAIL_PLACEHOLDER_LIST: tuple[str, ...] = (
        'anrede_line', 'anrede_short', 'firma', 'ceo_name',
        'strasse', 'plz', 'ort', 'datum_schreiben_1', 'datum_schreiben_2',
        'terminlink', 'ki_url_text',
    )
    _FORM_PLACEHOLDER_LIST: tuple[str, ...] = (
        'firma', 'ceo_name', 'anrede_short', 'anrede_line',
        'strasse', 'plz', 'ort', 'phone', 'website',
    )
    # The PDF recipient block. Every line is optional — replacing a placeholder
    # with fixed text (e.g. "Marketing Team") is a supported per-profile edit.
    _ADDRESS_PLACEHOLDER_LIST: tuple[str, ...] = (
        'firma', 'ceo_gender', 'ceo_name', 'strasse', 'plz', 'ort',
    )
    # Placeholder -> the i18n key describing it in the "Insert field" menu.
    _PLACEHOLDER_KEYS: dict[str, str] = {
        'anrede_line': K.templates.ph_anrede_line,
        'anrede_short': K.templates.ph_anrede_short,
        'firma': K.templates.ph_firma,
        'ceo_name': K.templates.ph_ceo_name,
        'ceo_gender': K.templates.ph_ceo_gender,
        'strasse': K.templates.ph_strasse,
        'plz': K.templates.ph_plz,
        'ort': K.templates.ph_ort,
        'datum_schreiben_1': K.templates.ph_datum_schreiben_1,
        'datum_schreiben_2': K.templates.ph_datum_schreiben_2,
        'terminlink': K.templates.ph_terminlink,
        'ki_url_text': K.templates.ph_ki_url_text,
        'phone': K.templates.ph_phone,
        'website': K.templates.ph_website,
    }

    # Template family -> the strings that differ between the editor tabs.
    _PLACEHOLDER_LISTS: dict[str, tuple[str, ...]] = {
        'email':   _EMAIL_PLACEHOLDER_LIST,
        'forms':   _FORM_PLACEHOLDER_LIST,
        'address': _ADDRESS_PLACEHOLDER_LIST,
    }
    _PLACEHOLDER_REFS: dict[str, str] = {
        'email':   _EMAIL_PLACEHOLDER_REF,
        'forms':   _FORM_PLACEHOLDER_REF,
        'address': _ADDRESS_PLACEHOLDER_REF,
    }

    def _build_template_tab(self, names: list[str], *, kind: str) -> QWidget:
        """Build a QWidget containing one inner editor-tab per template name.

        Args:
            names: Ordered list of template keys.
            kind: Template family — ``'email'`` (email/letter bodies),
                ``'forms'`` (contact-form bodies) or ``'address'`` (the PDF
                recipient block). Selects the placeholder list, the reference
                strip and whether markup buttons are offered.

        Returns:
            A QWidget ready to be added to ``self._inner_tabs``.
        """
        outer = QWidget()
        vbox = QVBoxLayout(outer)
        vbox.setContentsMargins(6, 6, 6, 6)
        vbox.setSpacing(4)

        # Top bar: Active set label + Save All + Reload
        top_row = QHBoxLayout()
        all_names = {
            **self._EMAIL_TEMPLATE_NAMES,
            **self._FORM_TEMPLATE_NAMES,
            **self._ADDRESS_TEMPLATE_NAMES,
        }
        top_row.addStretch()
        save_all_btn = QPushButton(f"💾 {self.i18n.t(K.templates.save_all)}")
        save_all_btn.setStyleSheet(
            f"background-color: {ThemeManager.instance().color('accent_green')}; color: white; font-weight: bold;"
        )
        save_all_btn.clicked.connect(self.save_all_templates)
        top_row.addWidget(save_all_btn)
        reload_btn = QPushButton(f"🔄 {self.i18n.t(K.common.reload)}")
        reload_btn.clicked.connect(self.reload_templates)
        top_row.addWidget(reload_btn)
        vbox.addLayout(top_row)

        # One inner tab per template
        inner = QTabWidget()
        for name in names:
            tab_widget = QWidget()
            tab_layout = QVBoxLayout(tab_widget)
            tab_layout.setContentsMargins(4, 4, 4, 4)
            tab_layout.setSpacing(4)

            editor = QTextEdit()
            editor.setFont(QFont("Consolas", 10))
            editor.setPlaceholderText(f"{name}.txt")
            self.editors[name] = editor
            editor.textChanged.connect(self._refresh_ki_banner)
            tab_layout.addWidget(editor)

            save_btn = QPushButton(f"💾 {name}")
            save_btn.clicked.connect(lambda _checked=False, n=name: self.save_template(n))
            tab_layout.addWidget(save_btn)

            inner.addTab(tab_widget, all_names.get(name, name))

        # Warning surface: in e-mail-only mode a template that still carries
        # {ki_url_text} leaves a blank paragraph, and any sentence about the
        # recipient's website becomes untrue. The app never edits the text —
        # the customer does — so it says so where the text is edited.
        if kind in ('email', 'letter'):
            banner = QLabel("")
            banner.setWordWrap(True)
            banner.setStyleSheet(
                "font-size: 11px; font-weight: bold; padding: 4px; color: "
                f"{ThemeManager.instance().color('warning_text')};"
            )
            banner.setVisible(False)
            self._ki_banners.append(banner)
            vbox.addWidget(banner)

        # Markup / placeholder toolbar — sits above the inner tab bar and
        # acts on whichever editor tab is currently active.
        vbox.addLayout(self._build_template_toolbar(inner, names, kind=kind))
        vbox.addWidget(inner, stretch=1)

        # Placeholder reference strip. The address block also gets a format
        # note, because a fully static block is a supported (and unobvious) edit.
        if kind == 'address':
            from workers.pdf_generator import PDFConfig
            note = QLabel(
                self.i18n.t(K.templates.address_hint).format(
                    max_lines=PDFConfig().max_address_lines
                )
            )
            note.setWordWrap(True)
            note.setStyleSheet(
                "font-size: 11px; padding: 2px 4px; color: "
                f"{ThemeManager.instance().color('text_placeholder')};"
            )
            vbox.addWidget(note)

        hint = QLabel(self._PLACEHOLDER_REFS[kind])
        hint.setWordWrap(True)
        hint.setStyleSheet("font-size: 10px; color: #888; padding: 2px 4px;")
        vbox.addWidget(hint)

        return outer

    def _build_template_toolbar(
        self, inner: QTabWidget, names: list[str], *, kind: str
    ) -> QHBoxLayout:
        """Build the markup/placeholder toolbar for a set of template editors.

        Formatting buttons (bold, alignment, colour, spacing) are shown only for
        email/letter templates — contact-form bodies are sent as raw text and the
        PDF address block is drawn line by line, so the tags would appear
        literally in both. The "Insert field" dropdown is always shown, with a
        placeholder list matching the template kind.

        Args:
            inner: The tab widget whose active tab selects the target editor.
            names: Template keys in the same order as ``inner``'s tabs.
            kind: Template family — see :meth:`_build_template_tab`.

        Returns:
            A populated horizontal layout ready to add above the inner tab bar.
        """
        i18n = self.i18n
        row = QHBoxLayout()
        row.setContentsMargins(2, 2, 2, 0)
        row.setSpacing(4)

        def active_editor() -> QTextEdit | None:
            idx = inner.currentIndex()
            return self.editors.get(names[idx]) if 0 <= idx < len(names) else None

        if kind == 'email':
            for label_key, tip_key, glyph, open_tag, close_tag in self._FORMAT_BUTTONS:
                btn = QPushButton(f"{glyph} {i18n.t(label_key)}")
                tag_hint = f"{open_tag}…{close_tag}" if close_tag else open_tag
                btn.setToolTip(f"{i18n.t(tip_key)}  ({tag_hint})")
                btn.clicked.connect(
                    lambda _c=False, o=open_tag, s=close_tag: self._insert_template_tag(
                        active_editor(), o, s
                    )
                )
                row.addWidget(btn)

            sep = QFrame()
            sep.setFrameShape(QFrame.Shape.VLine)
            sep.setFrameShadow(QFrame.Shadow.Sunken)
            row.addWidget(sep)

        row.addStretch()

        field_btn = QToolButton()
        field_btn.setText(
            f"➕ {i18n.t(K.templates.toolbar_insert_field)} ▾"
        )
        field_btn.setToolTip(
            i18n.t(K.templates.toolbar_insert_field_tip)
        )
        field_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(field_btn)
        placeholders = self._PLACEHOLDER_LISTS[kind]
        for ph in placeholders:
            desc = i18n.t(self._PLACEHOLDER_KEYS[ph])
            act = menu.addAction(f"{{{ph}}}  —  {desc}")
            act.triggered.connect(
                lambda _c=False, p=ph: self._insert_template_tag(
                    active_editor(), f"{{{p}}}", ""
                )
            )
        field_btn.setMenu(menu)
        row.addWidget(field_btn)

        return row

    def _insert_template_tag(
        self, editor: QTextEdit | None, open_tag: str, close_tag: str = ""
    ) -> None:
        """Wrap the selected text in *open_tag*/*close_tag*, or insert at the cursor.

        With a selection and a closing tag, the selection is wrapped. Otherwise
        ``open_tag + close_tag`` is inserted and the cursor is placed between them
        (when there is a closing tag) so the user can type straight away.

        Args:
            editor: Target editor, or None (no-op) when no tab is active.
            open_tag: Text inserted before the selection / at the cursor.
            close_tag: Text inserted after the selection. Empty = plain insert.
        """
        if editor is None:
            return
        cursor = editor.textCursor()
        if cursor.hasSelection() and close_tag:
            cursor.insertText(f"{open_tag}{cursor.selectedText()}{close_tag}")
        else:
            cursor.insertText(open_tag + close_tag)
            if close_tag:
                cursor.setPosition(cursor.position() - len(close_tag))
                editor.setTextCursor(cursor)
        editor.setFocus()

    def load_template_sets(self) -> None:
        """Reload all template editors from the active profile on disk.

        Called by MainWindow when the active profile switches.
        """
        self.load_all_templates()

    def load_all_templates(self) -> None:
        """Populate each editor from its template file on disk."""
        for name, editor in self.editors.items():
            try:
                content = self.template_loader.get_template(name)
                editor.setPlainText(content)
            except Exception as exc:
                logger.warning(f"Failed to load template '{name}': {exc}")
                editor.setPlainText(f"# Error loading template: {exc}")
        self._refresh_ki_banner()

    def _templates_using_ki(self) -> list:
        """Return the names of open templates that still use ``{ki_url_text}``."""
        return [
            name for name, editor in self.editors.items()
            if uses_ki_token(editor.toPlainText())
        ]

    def _refresh_ki_banner(self) -> None:
        """Warn in the editor when a template contradicts the e-mail-only mode.

        The token renders as an empty paragraph without a website, and any
        sentence claiming the website was read becomes untrue. Neither is
        something the app may silently rewrite, so it is flagged where the
        text is edited.
        """
        if not self._ki_banners:
            return
        offenders = (
            self._templates_using_ki()
            if is_email_only(self._current_lead_mode()) else []
        )
        text = self.i18n.t(K.company.ki_banner_email_only).format(tokens="{ki_url_text}", names=", ".join(offenders))
        for banner in self._ki_banners:
            banner.setText(text)
            banner.setVisible(bool(offenders))

    def save_template(self, template_name: str) -> None:
        """Write one template editor's content to disk after placeholder check.

        Args:
            template_name: Key of the template to save (e.g. ``'email_1'``).
        """
        editor = self.editors.get(template_name)
        if not editor:
            return
        content = editor.toPlainText()
        unknown = _find_unknown_placeholders(content)
        if unknown:
            names_str = ", ".join(f"{{{n}}}" for n in unknown)
            reply = QMessageBox.warning(
                self,
                self.i18n.t(K.templates.unknown_placeholders_title),
                self.i18n.t(K.templates.unknown_placeholders_text, names=names_str),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        # Asked on save as well as shown in the banner: this is the moment the
        # customer is actually looking at the text they need to change.
        if is_email_only(self._current_lead_mode()) and uses_ki_token(content):
            reply = QMessageBox.warning(
                self,
                self.i18n.t(K.templates.ki_in_email_only_title),
                self.i18n.t(K.templates.ki_in_email_only_text).format(tokens="{ki_url_text}"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        try:
            self.template_loader.save_template(template_name, content)
            QMessageBox.information(
                self,
                self.i18n.t(K.common.success),
                f"✅ {template_name}.txt {self.i18n.t(K.common.saved)}",
            )
        except Exception as exc:
            logger.error(f"Failed to save {template_name}: {exc}")
            QMessageBox.critical(
                self, self.i18n.t(K.common.error),
                f"Failed to save {template_name}:\n{exc}",
            )

    def reload_templates(self) -> None:
        """Discard unsaved editor changes and reload from disk after confirmation."""
        reply = QMessageBox.question(
            self,
            self.i18n.t(K.templates.reload_title),
            self.i18n.t(K.templates.reload_confirm),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.load_all_templates()

    def save_all_templates(self) -> None:
        """Write all editor contents to disk without placeholder check."""
        saved = 0
        for name, editor in self.editors.items():
            try:
                self.template_loader.save_template(name, editor.toPlainText())
                saved += 1
            except Exception as exc:
                logger.error(f"Failed to save {name}: {exc}")
        QMessageBox.information(
            self,
            self.i18n.t(K.common.success),
            f"✅ {saved}/{len(self.editors)} "
            f"{self.i18n.t(K.templates.templates_saved)}",
        )


# ─────────────────────────────────────────────────────────────────────────────
def _save_style() -> str:
    return (
        "background-color: #4CAF50; color: white; font-weight: bold;"
        " padding: 6px 20px; border-radius: 4px;"
    )
