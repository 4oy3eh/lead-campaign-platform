"""ProfileManagerDialog — table overview of all company profiles.

Built for installations with many profiles (80+), where the combobox +
one-at-a-time buttons in CompanyTab stop scaling.

Column layout follows what the table is actually used for — picking a profile.
The name therefore gets the room, and the SMTP details it used to spell out
(host, from-address, password, sender name) collapse into a single "configured"
tick: whether SMTP works is the only thing worth seeing at a glance, and the
four columns it replaced pushed the name into a narrow strip. Next to it a
"Replies" tick says whether the reply mailbox (IMAP keys of the From address)
is set up — without it the profile's followups are not sent. Alongside sit
the two numbers that say what a profile is doing — mails already sent and
companies still queued — plus its position in the list.

Only the presentation changed: profiles are still read through ProfileManager
exactly as before, and the two counters come from read-only aggregates, so a
profile written by an older version renders unchanged.

The dialog never touches MainWindow directly: all mutations go through
ProfileManager and are announced via Qt signals that CompanyTab re-emits
to the rest of the application.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from shared import ses_identities
from shared.campaign_settings import (
    BACKEND_SES,
    MAIL_BACKEND,
    delivery_credentials,
)
from shared.i18n import get_i18n
from shared.i18n_keys import K
from shared.reply_mailbox import mailbox_problem
from ui.widgets.async_probe import start_probe
from ui.widgets.copyable_table import CopyableTableWidget

if TYPE_CHECKING:
    from controllers.stats_controller import StatsController

logger = logging.getLogger(__name__)

_COL_INDEX = 0
_COL_ACTIVE = 1
_COL_NAME = 2
_COL_SENDER = 3        # from_name — the person the firm signs as
_COL_SENDER_EMAIL = 4  # from_email — the identity Amazon SES judges
_COL_SMTP = 5
_COL_SES = 6     # would SES accept this sender? (ses_identities)
_COL_REPLY = 7   # reply mailbox set up? (followups need it — reply_scanner gate)
_COL_SENT = 8
_COL_QUEUED = 9
_COL_COUNT = 10

#: Hidden per-row payload: the text the search box matches against. Keeping the
#: from-address, host and sender name searchable costs nothing and means
#: dropping their columns did not also drop the ability to find a profile by them.
_ROLE_HAYSTACK = Qt.ItemDataRole.UserRole + 1
#: Hidden per-row payload: numeric sort key for the count columns, so "12"
#: sorts after "9" instead of lexicographically before it.
_ROLE_SORT = Qt.ItemDataRole.UserRole + 2
#: Hidden per-row payload on the SES cell: that row's From address. The SES
#: verdict arrives after the table is already drawn, and repainting it must not
#: mean re-reading 92 profile.json files to find out whose address is whose.
_ROLE_FROM_EMAIL = Qt.ItemDataRole.UserRole + 3

#: Glyph and sort rank per SES verdict. Unverified ranks below verified so one
#: click groups "needs work" together, the way the Replies column uses -1.
_SES_CELLS = {
    ses_identities.STATUS_VERIFIED: ("✓", 2),
    ses_identities.STATUS_DISABLED: ("⚠", 1),
    ses_identities.STATUS_PENDING: ("⚠", 1),
    ses_identities.STATUS_ABSENT: ("✗", 0),
    ses_identities.STATUS_NO_SENDER: ("—", -1),
    ses_identities.STATUS_UNKNOWN: ("…", -1),
}


class _SortableItem(QTableWidgetItem):
    """Table cell that sorts on a stored number instead of its text.

    ``QTableWidget`` compares display strings, so "12" would sort before "9"
    and the ✓/— SMTP column would sort alphabetically. Cells that carry a
    :data:`_ROLE_SORT` value compare on that instead.
    """

    def __lt__(self, other: QTableWidgetItem) -> bool:
        """Order by the numeric sort key, falling back to text comparison."""
        mine = self.data(_ROLE_SORT)
        theirs = other.data(_ROLE_SORT)
        if mine is not None and theirs is not None:
            return float(mine) < float(theirs)
        return super().__lt__(other)


class ProfileManagerDialog(QDialog):
    """Searchable table of all profiles with bulk management actions.

    Args:
        profile_manager: Shared ProfileManager instance.
        parent: Parent widget (CompanyTab).

    Signals:
        profile_apply_requested: User clicked Activate — payload is the
            profile name. CompanyTab forwards this to profile_switched.
        profiles_changed: One or more profiles were deleted.
        profile_renamed: A profile was renamed — (old_name, new_name).
    """

    profile_apply_requested = pyqtSignal(str)
    profiles_changed = pyqtSignal()
    profile_renamed = pyqtSignal(str, str)

    def __init__(
        self,
        profile_manager,
        parent: QWidget | None = None,
        stats: StatsController | None = None,
    ) -> None:
        """Build the dialog.

        Args:
            profile_manager: Shared ProfileManager instance.
            parent: Parent widget (CompanyTab).
            stats: Optional statistics controller, used only for the
                read-only counter columns. Without it — or when its reads
                fail — the counters render as "—" and everything else works
                unchanged.
        """
        super().__init__(parent)
        self.profile_mgr = profile_manager
        self._stats = stats
        self.i18n = get_i18n()
        #: Probe runners held until they answer; a collected runner drops its
        #: pending signal and the result never arrives (ui.widgets.async_probe).
        self._probes: set = set()

        self.setWindowTitle(
            self.i18n.t(K.profile_manager.title)
        )
        self.setMinimumSize(860, 520)
        self._build_ui()
        self._reload_table()

    # -------------------------------------------------------------------------
    # Counters
    # -------------------------------------------------------------------------

    def _load_counters(self) -> tuple[dict, dict, bool]:
        """Fetch the sent and queued counts for all profiles.

        Two indexed aggregates, not one query per row — the table is built for
        installations with 80+ profiles. Any failure degrades to "unavailable"
        so the dialog still opens.

        Returns:
            Tuple ``(sent_by_key, queued_by_profile_id, available)``. The flag
            separates "this profile has sent nothing" (a real 0) from "the
            counters could not be read" (rendered as a dash) — a profile absent
            from an aggregate simply has no rows.
        """
        self._replies = {}
        if self._stats is None:
            return {}, {}, False
        try:
            sent = self._stats.get_sent_counts_by_profile()
            self._replies = self._stats.get_reply_counts_by_profile()
            queued = self._stats.get_scheduled_counts_by_profile()
            return sent, queued, True
        except Exception as exc:
            logger.warning(f"Profile counters unavailable: {exc}")
            return {}, {}, False

    # -------------------------------------------------------------------------
    # UI
    # -------------------------------------------------------------------------

    def _build_ui(self) -> None:
        i18n = self.i18n
        layout = QVBoxLayout(self)

        # ── Search row ───────────────────────────────────────────────────────
        search_row = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(
            i18n.t(K.profile_manager.search_ph)
        )
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._apply_filter)
        search_row.addWidget(self.search_input, stretch=1)

        self.count_label = QLabel()
        self.count_label.setStyleSheet("color: #888;")
        search_row.addWidget(self.count_label)
        layout.addLayout(search_row)

        # One line of account-level truth above the grid. Sandbox state and an
        # enforcement hold are invisible in the identity listing and override
        # every per-row verdict, so a column of ticks under a paused account
        # would be the exact lie this dialog is meant to prevent.
        self.ses_banner = QLabel()
        self.ses_banner.setWordWrap(True)
        self.ses_banner.setStyleSheet("color: #888; font-size: 11px;")
        layout.addWidget(self.ses_banner)

        # ── Table ────────────────────────────────────────────────────────────
        self.table = CopyableTableWidget(0, _COL_COUNT)
        self.table.setHorizontalHeaderLabels([
            i18n.t(K.profile_manager.col_index),
            i18n.t(K.profile_manager.col_active),
            i18n.t(K.profile_manager.col_name),
            i18n.t(K.profile_manager.col_sender),
            i18n.t(K.profile_manager.col_sender_email),
            i18n.t(K.profile_manager.col_smtp),
            i18n.t(K.profile_manager.col_ses),
            i18n.t(K.profile_manager.col_reply),
            i18n.t(K.profile_manager.col_sent),
            i18n.t(K.profile_manager.col_queued),
        ])
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSortingEnabled(True)
        self.table.verticalHeader().setVisible(False)
        # The name and the From address are what the user reads; everything
        # else is a narrow badge. Both stretch, so neither squeezes the other
        # down to an ellipsis at 92 rows.
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(_COL_NAME, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(_COL_SENDER_EMAIL, QHeaderView.ResizeMode.Stretch)
        header.sortIndicatorChanged.connect(lambda *_: self._renumber())
        self.table.itemSelectionChanged.connect(self._update_button_state)
        self.table.itemDoubleClicked.connect(lambda _item: self._activate_selected())
        layout.addWidget(self.table)

        # ── Buttons ──────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()

        self.activate_btn = QPushButton(
            f"✅ {i18n.t(K.profile_manager.activate)}"
        )
        self.activate_btn.clicked.connect(self._activate_selected)
        btn_row.addWidget(self.activate_btn)

        self.rename_btn = QPushButton(
            f"✏️ {i18n.t(K.company.rename_profile)}"
        )
        self.rename_btn.clicked.connect(self._rename_selected)
        btn_row.addWidget(self.rename_btn)

        self.delete_btn = QPushButton(
            f"🗑 {i18n.t(K.profile_manager.delete_selected)}"
        )
        self.delete_btn.clicked.connect(self._delete_selected)
        btn_row.addWidget(self.delete_btn)

        self.ses_refresh_btn = QPushButton(
            f"🔄 {i18n.t(K.profile_manager.ses_refresh)}"
        )
        self.ses_refresh_btn.clicked.connect(self._refresh_ses)
        btn_row.addWidget(self.ses_refresh_btn)

        self.ses_copy_btn = QPushButton(
            i18n.t(K.profile_manager.ses_copy_missing)
        )
        self.ses_copy_btn.setToolTip(
            i18n.t(K.profile_manager.ses_copy_missing_tip)
        )
        self.ses_copy_btn.clicked.connect(self._copy_missing_domains)
        btn_row.addWidget(self.ses_copy_btn)

        self.ses_dkim_btn = QPushButton(
            i18n.t(K.profile_manager.ses_dkim)
        )
        self.ses_dkim_btn.clicked.connect(self._show_dkim)
        btn_row.addWidget(self.ses_dkim_btn)

        btn_row.addStretch()

        close_btn = QPushButton(i18n.t(K.common.close))
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)

        layout.addLayout(btn_row)

    # -------------------------------------------------------------------------
    # Data loading / filtering
    # -------------------------------------------------------------------------

    def _reload_table(self) -> None:
        """Fill the table from ProfileManager (one load_profile per row)."""
        active = self.profile_mgr.get_active_profile()
        names = self.profile_mgr.list_profiles()
        sent_by_key, queued_by_id, counters_ok = self._load_counters()
        # One snapshot for every row, the way _load_counters prefetches the
        # DB numbers once. Reading the cache only - no AWS call is made from
        # the GUI thread, so a cold cache renders as "not checked" rather than
        # freezing the dialog for a second.
        ses_state = ses_identities.cache_state(self._ses_region())

        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(names))
        for row, name in enumerate(names):
            self._fill_row(row, name, active, sent_by_key, queued_by_id,
                           counters_ok, ses_state)
        self.table.setSortingEnabled(True)
        self.table.sortItems(_COL_NAME)
        self._renumber()

        # Under Amazon SES the SMTP credentials no longer send anything -
        # they are only the reply mailbox, which the Replies column already
        # reports on. Hiding the column there keeps the grid from growing a
        # column per backend.
        self.table.setColumnHidden(_COL_SMTP, self._ses_is_active())

        self._apply_filter(self.search_input.text())
        self._update_button_state()
        self._paint_ses_state(ses_state)
        self._maybe_fetch_ses(ses_state)

    def _fill_row(
        self,
        row: int,
        name: str,
        active: str,
        sent_by_key: dict,
        queued_by_id: dict,
        counters_ok: bool,
        ses_state=None,
    ) -> None:
        """Render one profile into table row *row*.

        Args:
            row: Table row index.
            name: Profile display name.
            active: Name of the currently active profile.
            sent_by_key: ``{sent_log profile key: count}``.
            queued_by_id: ``{profile UUID: queued company count}``.
            counters_ok: Whether the aggregates were readable at all.
        """
        data = self.profile_mgr.load_profile_for_display(name)
        smtp = data.get("smtp", {})
        sender = data.get("sender", {})
        is_active = name == active

        index_item = QTableWidgetItem("")
        index_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, _COL_INDEX, index_item)

        active_item = QTableWidgetItem("●" if is_active else "")
        active_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, _COL_ACTIVE, active_item)

        name_item = QTableWidgetItem(name)
        if is_active:
            font = name_item.font()
            font.setBold(True)
            name_item.setFont(font)
        # Columns that were dropped stay searchable through this hidden
        # payload. from_name is in here because the Sender column shows it:
        # without it the search box could not find the very name on screen.
        name_item.setData(_ROLE_HAYSTACK, " ".join((
            name, smtp.get("from_email", ""), smtp.get("from_name", ""),
            smtp.get("host", ""), smtp.get("username", ""),
            sender.get("name", ""),
        )).lower())
        self.table.setItem(row, _COL_NAME, name_item)

        # Who the firm signs as, and the address SES judges. Both were
        # deliberately dropped once as noise; they are back because "which
        # profiles can actually send" cannot be read without them.
        from_name = str(smtp.get("from_name", "") or "").strip()
        from_email = str(smtp.get("from_email", "") or "").strip()

        sender_item = QTableWidgetItem(from_name or "—")
        sender_item.setToolTip(from_name)
        self.table.setItem(row, _COL_SENDER, sender_item)

        email_item = QTableWidgetItem(from_email or "—")
        email_item.setToolTip(from_email)
        self.table.setItem(row, _COL_SENDER_EMAIL, email_item)

        self.table.setItem(row, _COL_SES, self._ses_item(from_email, ses_state))

        # "Configured" means a campaign could actually send: a host, an
        # account and a password. Anything missing is what the user needs to
        # see, not which particular field it was.
        configured = all((
            smtp.get("host"),
            smtp.get("username") or smtp.get("user") or smtp.get("from_email"),
            smtp.get("password"),
        ))
        smtp_item = _SortableItem("✓" if configured else "—")
        smtp_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        smtp_item.setToolTip(
            f"{smtp.get('host', '')}  ·  {smtp.get('from_email', '')}"
            if configured
            else self.i18n.t(K.profile_manager.smtp_incomplete)
        )
        smtp_item.setData(_ROLE_SORT, 1 if configured else 0)
        self.table.setItem(row, _COL_SMTP, smtp_item)

        # Same verdict a followup gets first: without a reply mailbox (the
        # From address's IMAP keys) its followups are not sent. With 80+
        # profiles this column is where the missing ones become visible.
        # Resolved like the send path: the firm's own keys, else the app-wide
        # reply mailbox — otherwise every profile would show ⚠ while followups
        # run fine on the global setting.
        # Waiting / answered, not a tick. The tick used to mean "this firm has
        # a reply mailbox", which after the mailbox resolution was unified is
        # true of every firm with SMTP credentials - i.e. exactly what the SMTP
        # column beside it already says. A profile that genuinely cannot be
        # checked still gets the warning, because that one stops its followups.
        reply_problem = mailbox_problem(
            {"smtp": smtp}, getattr(self.profile_mgr, "config", None)
        )
        waiting, answered = self._replies.get(
            self._sent_key(self._profile_id(name)), (0, 0)
        )
        if reply_problem:
            reply_item = _SortableItem("⚠")
            reply_item.setToolTip(
                self.i18n.t(K.profile_manager.reply_missing, reason=reply_problem)
            )
            reply_item.setData(_ROLE_SORT, -1)
        else:
            reply_item = _SortableItem(f"{waiting} / {answered}")
            reply_item.setToolTip(self.i18n.t(K.profile_manager.reply_counts))
            reply_item.setData(_ROLE_SORT, answered)
        reply_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, _COL_REPLY, reply_item)

        profile_id = self._profile_id(name)
        # A profile missing from an aggregate has simply sent nothing, so it
        # shows 0; a dash is reserved for "counters could not be read".
        default = 0 if counters_ok else None
        sent = sent_by_key.get(self._sent_key(profile_id), default)
        queued = queued_by_id.get(profile_id, default)
        self.table.setItem(row, _COL_SENT, self._count_item(sent))
        self.table.setItem(row, _COL_QUEUED, self._count_item(queued))

    def _ses_region(self) -> str:
        """The AWS region the SES verdicts must come from, or ``''``.

        Identities are per-region, so a snapshot taken for another one is not
        an answer and :func:`shared.ses_identities.cached_index` treats it as a
        miss. Reached through ``profile_mgr.config`` the same way the Replies
        column reaches the app config, because this dialog is handed a profile
        manager and nothing else.
        """
        config = getattr(self.profile_mgr, "config", None)
        if config is None:
            return ""
        return delivery_credentials(config).get("aws_region", "")

    def _ses_is_active(self) -> bool:
        """True when Amazon SES is the delivery backend right now."""
        config = getattr(self.profile_mgr, "config", None)
        settings = config.settings if config is not None else None
        return MAIL_BACKEND.resolve(config=settings) == BACKEND_SES

    def _ses_credentials(self) -> dict:
        """The AWS credentials, read as one unit, or blanks."""
        config = getattr(self.profile_mgr, "config", None)
        if config is None:
            return {}
        return delivery_credentials(config)

    def _maybe_fetch_ses(self, state) -> None:
        """Start one background lookup, but only when it can answer.

        Deliberately does nothing when the credentials are incomplete: no
        request is constructed at all, so the common "Tim has not sent the keys
        yet" state costs no network and reports itself as unchecked rather than
        as a failure. Also does nothing when a snapshot is already in hand or a
        fetch is already running.
        """
        if state is not None and (state.index is not None or state.in_flight):
            return
        if not ses_identities.credentials_complete(self._ses_credentials()):
            return
        self._refresh_ses()

    def _refresh_ses(self) -> None:
        """[Button: Refresh from AWS] Re-read the identities off the GUI thread.

        ``load_identity_index`` never raises and stores its own result, so this
        dialog can be closed while the call is in flight without wasting it -
        the Company tab picks the same snapshot up on its next paint.
        """
        credentials = self._ses_credentials()
        if not ses_identities.credentials_complete(credentials):
            self._paint_ses_state(ses_identities.cache_state(self._ses_region()))
            return

        ses_identities.clear_cache()
        self._paint_ses_state(ses_identities.IndexResult(in_flight=True))
        start_probe(
            self,
            self.ses_refresh_btn,
            lambda: ses_identities.load_identity_index(credentials),
            self._on_ses_loaded,
            self._probes,
        )

    def _on_ses_loaded(self, state) -> None:
        """[AsyncRunner] Repaint the SES column from a finished lookup."""
        self._fill_ses_column(state)
        self._paint_ses_state(state)
        self._update_button_state()

    def _fill_ses_column(self, state) -> None:
        """Rewrite only the SES column.

        Not ``_reload_table()``: that is 94 profiles × four filesystem reads
        and it throws the selection and the sort away. Each cell already
        carries its own From address under :data:`_ROLE_FROM_EMAIL`, so this
        pass touches nothing but the one column.
        """
        selected = set(self._selected_names())

        self.table.setSortingEnabled(False)
        for row in range(self.table.rowCount()):
            cell = self.table.item(row, _COL_SES)
            from_email = (cell.data(_ROLE_FROM_EMAIL) if cell else "") or ""
            self.table.setItem(row, _COL_SES, self._ses_item(from_email, state))
        self.table.setSortingEnabled(True)
        self._renumber()

        # Re-enabling the sort may have moved rows, so the selection is
        # restored by profile name rather than by index.
        if selected:
            self.table.clearSelection()
            for row in range(self.table.rowCount()):
                item = self.table.item(row, _COL_NAME)
                if item is not None and item.text() in selected:
                    self.table.selectRow(row)

    def _paint_ses_state(self, state) -> None:
        """Write the banner line and enable or disable the two SES buttons."""
        i18n = self.i18n
        credentials = self._ses_credentials()
        configured = ses_identities.credentials_complete(credentials)
        index = getattr(state, "index", None)
        in_flight = bool(getattr(state, "in_flight", False))
        error = getattr(state, "error", "") or ""

        self.ses_refresh_btn.setEnabled(configured and not in_flight)
        self.ses_copy_btn.setEnabled(index is not None)

        colour = "#888"
        if not configured:
            text = i18n.t(K.profile_manager.ses_unconfigured)
        elif in_flight:
            text = i18n.t(K.profile_manager.ses_checking)
        elif index is None:
            colour = "#D08000"
            text = error or i18n.t(K.profile_manager.ses_unknown)
        else:
            ready = sum(
                1
                for row in range(self.table.rowCount())
                if self.table.item(row, _COL_SES) is not None
                and index.status_for(
                    self.table.item(row, _COL_SES).data(_ROLE_FROM_EMAIL) or ""
                ) == ses_identities.STATUS_VERIFIED
            )
            stamp = index.fetched_at.strftime("%H:%M") if index.fetched_at else "?"
            text = i18n.t(K.profile_manager.ses_summary).format(
                identities=len(index.rows), region=index.region or "?",
                time=stamp, ready=ready, total=self.table.rowCount(),
            )
            if not index.rows:
                # The commonest way to get here is the right keys pointed at
                # the wrong region: identities are per-region, so an account
                # with fourteen of them reports zero from a region they are
                # not in, and every profile renders ✗.
                colour = "#D08000"
                text = i18n.t(K.profile_manager.ses_empty_region).replace("{region}", index.region or "?") + f"  ·  {text}"

            problem = index.account_problem
            if problem:
                colour = "#D08000"
                text = f"⚠ {problem}  ·  {text}"
            elif index.sandbox:
                colour = "#D08000"
                text = (
                    f"⚠ {i18n.t(K.profile_manager.ses_sandbox)}"
                    f"  ·  {text}"
                )
            if not self._ses_is_active():
                text = (
                    f"{i18n.t(K.profile_manager.ses_preview)}"
                    f"  ·  {text}"
                )

        self.ses_banner.setStyleSheet(f"color: {colour}; font-size: 11px;")
        self.ses_banner.setText(text)

    def _copy_missing_domains(self) -> None:
        """[Button] Put the domains still to verify on the clipboard.

        Scoped to the rows currently shown, which is what the row numbers and
        the count label already mean, so a filtered view copies a filtered
        list. One domain per line — the input the SES and Hetzner verification
        script takes.
        """
        state = ses_identities.cache_state(self._ses_region())
        if state.index is None:
            return

        addresses = [
            (self.table.item(row, _COL_SES).data(_ROLE_FROM_EMAIL) or "")
            for row in range(self.table.rowCount())
            if not self.table.isRowHidden(row)
            and self.table.item(row, _COL_SES) is not None
        ]
        domains = state.index.missing_domains(addresses)
        QApplication.clipboard().setText("\n".join(domains))

        self.ses_banner.setStyleSheet("color: #888; font-size: 11px;")
        self.ses_banner.setText(
            self.i18n.t(K.profile_manager.ses_copied).format(count=len(domains))
        )
        logger.info(f"Copied {len(domains)} unverified sender domains to the clipboard")

    def _selected_identity(self) -> Optional[str]:
        """Which SES identity answers for the single selected row, if any.

        Returns:
            The identity name, or None when the selection is not exactly one
            row, no snapshot has been read, or neither the row's address nor
            its domain is an identity in this account.
        """
        rows = [
            index.row()
            for index in self.table.selectionModel().selectedRows()
            if not self.table.isRowHidden(index.row())
        ] if self.table.selectionModel() is not None else []
        if len(rows) != 1:
            return None

        cell = self.table.item(rows[0], _COL_SES)
        if cell is None:
            return None
        snapshot = ses_identities.cached_index(self._ses_region())
        if snapshot is None:
            return None
        return snapshot.identity_for(cell.data(_ROLE_FROM_EMAIL) or "")

    def _show_dkim(self) -> None:
        """[Button: DKIM details] Ask SES about the selected row's identity."""
        identity = self._selected_identity()
        if identity is None:
            return
        credentials = self._ses_credentials()
        start_probe(
            self,
            self.ses_dkim_btn,
            lambda: ses_identities.fetch_dkim(credentials, identity),
            self._show_dkim_result,
            self._probes,
        )

    def _show_dkim_result(self, info) -> None:
        """[AsyncRunner] Render one identity's DKIM state.

        The CNAME pairs are the point of this panel: SES hands back bare
        tokens, and a token pasted into a DNS panel achieves nothing. They are
        shown in full and the text is selectable so they can be copied
        straight out.
        """
        i18n = self.i18n
        if info.error:
            QMessageBox.warning(
                self,
                i18n.t(K.common.warning),
                f"{info.identity}\n\n{info.error}",
            )
            return

        lines = [
            info.identity,
            "",
            f"DKIM: {info.status or '?'}"
            f"  ·  {'signing' if info.signing_enabled else 'NOT signing'}"
            f"{'  ·  ' + info.origin if info.origin else ''}",
        ]
        if info.last_checked:
            lines.append(
                i18n.t(K.profile_manager.dkim_checked).replace("{when}", info.last_checked)
            )
        if info.nameserver:
            lines.append(
                i18n.t(K.profile_manager.dkim_nameserver).replace("{host}", info.nameserver)
            )
        if info.records:
            lines.append("")
            lines.append(
                i18n.t(K.profile_manager.dkim_records)
            )
            lines.extend(f"  {name}  CNAME  {value}" for name, value in info.records)

        box = QMessageBox(self)
        box.setIcon(
            QMessageBox.Icon.Information if info.ok else QMessageBox.Icon.Warning
        )
        box.setWindowTitle(
            i18n.t(K.profile_manager.ses_dkim)
        )
        box.setText("\n".join(lines))
        # Selectable so the records can be copied into the DNS panel.
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.exec()

    def _ses_item(self, from_email: str, state) -> _SortableItem:
        """Build one SES cell: would Amazon SES accept this sender?

        Pure and local — the verdict comes from a snapshot the caller already
        holds, never from a call made here. The dialog must paint instantly
        and must never block on the network.

        Args:
            from_email: That row's From address.
            state: The :class:`shared.ses_identities.IndexResult` for this
                reload, or None when nothing has been looked up.

        Returns:
            A cell carrying the glyph, a tooltip that says what to do about it,
            the sort rank, and the address under :data:`_ROLE_FROM_EMAIL` so a
            later repaint does not have to re-read the profile.
        """
        i18n = self.i18n
        index = getattr(state, "index", None)

        if not from_email:
            status, identity = ses_identities.STATUS_NO_SENDER, None
        elif index is None:
            status, identity = ses_identities.STATUS_UNKNOWN, None
        else:
            status, identity = index.resolve(from_email)

        glyph, rank = _SES_CELLS.get(
            status, _SES_CELLS[ses_identities.STATUS_UNKNOWN]
        )

        if status == ses_identities.STATUS_VERIFIED:
            tip = i18n.t(K.profile_manager.ses_verified).replace("{identity}", identity or "")
        elif status == ses_identities.STATUS_PENDING:
            tip = i18n.t(K.profile_manager.ses_pending).replace("{identity}", identity or "")
        elif status == ses_identities.STATUS_DISABLED:
            tip = i18n.t(K.profile_manager.ses_disabled).replace("{identity}", identity or "")
        elif status == ses_identities.STATUS_ABSENT:
            tip = i18n.t(K.profile_manager.ses_absent)
        elif status == ses_identities.STATUS_NO_SENDER:
            tip = i18n.t(K.profile_manager.ses_no_sender)
        else:
            error = getattr(state, "error", "") if state is not None else ""
            tip = error or i18n.t(K.profile_manager.ses_unknown)

        item = _SortableItem(glyph)
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        item.setToolTip(tip)
        item.setData(_ROLE_SORT, rank)
        item.setData(_ROLE_FROM_EMAIL, from_email)
        return item

    def _profile_id(self, name: str) -> str:
        """Return a profile's stable UUID, or '' when it cannot be resolved."""
        try:
            return self.profile_mgr.get_profile_id(name) or ""
        except Exception as exc:
            logger.debug(f"No profile id for {name!r}: {exc}")
            return ""

    @staticmethod
    def _sent_key(profile_id: str) -> str:
        """Map a profile UUID to its ``sent_log`` key.

        Mirrors ``SentLogRepository.profile_key`` (``database.profile_tables.suffix``)
        rather than importing the database layer into the UI.

        Args:
            profile_id: Profile UUID.
        """
        if not profile_id:
            return ""
        return re.sub(r"[^a-z0-9]", "_", profile_id.lower()).strip("_") or "default"

    def _count_item(self, value) -> QTableWidgetItem:
        """Build a right-aligned, numerically sortable counter cell.

        Args:
            value: The count, or None when counters are unavailable.
        """
        item = _SortableItem("—" if value is None else f"{value:,}".replace(",", " "))
        item.setTextAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        item.setData(_ROLE_SORT, -1 if value is None else int(value))
        return item

    def _renumber(self) -> None:
        """Write the position column after every sort or filter change.

        The number reflects what the user is looking at, so it follows the
        visible order rather than a fixed identity.
        """
        position = 0
        for row in range(self.table.rowCount()):
            item = self.table.item(row, _COL_INDEX)
            if item is None:
                continue
            if self.table.isRowHidden(row):
                item.setText("")
                continue
            position += 1
            item.setText(str(position))

    def _apply_filter(self, text: str) -> None:
        """Hide rows not matching *text* in name, address, host or sender."""
        needle = text.strip().lower()
        visible = 0
        for row in range(self.table.rowCount()):
            name_item = self.table.item(row, _COL_NAME)
            haystack = (name_item.data(_ROLE_HAYSTACK) if name_item else "") or ""
            match = needle in haystack
            self.table.setRowHidden(row, not match)
            if match:
                visible += 1
        self._renumber()
        self.count_label.setText(
            self.i18n.t(K.profile_manager.count).format(visible=visible, total=self.table.rowCount())
        )

    def _selected_names(self) -> list[str]:
        """Return profile names of currently selected (visible) rows."""
        names = []
        for index in self.table.selectionModel().selectedRows():
            if not self.table.isRowHidden(index.row()):
                item = self.table.item(index.row(), _COL_NAME)
                if item:
                    names.append(item.text())
        return names

    def _update_button_state(self) -> None:
        selected = self._selected_names()
        self.activate_btn.setEnabled(len(selected) == 1)
        self.rename_btn.setEnabled(len(selected) == 1)
        self.delete_btn.setEnabled(bool(selected))
        # DKIM is one 234 ms call per identity, so it is offered for a single
        # row and only when there is an identity to ask about. The 80 domains
        # that are not identities at all have no DKIM to report — for those the
        # answer is the copy-missing-domains button beside it.
        self.ses_dkim_btn.setEnabled(self._selected_identity() is not None)

    # -------------------------------------------------------------------------
    # Actions
    # -------------------------------------------------------------------------

    def _activate_selected(self) -> None:
        names = self._selected_names()
        if len(names) != 1:
            return
        name = names[0]
        if name == self.profile_mgr.get_active_profile():
            return
        self.profile_apply_requested.emit(name)
        self._reload_table()

    def _rename_selected(self) -> None:
        i18n = self.i18n
        names = self._selected_names()
        if len(names) != 1:
            return
        old_name = names[0]
        new_name, ok = QInputDialog.getText(
            self, i18n.t(K.company.rename_profile),
            i18n.t(K.company.rename_profile_name),
            text=old_name,
        )
        new_name = new_name.strip()
        if not ok or not new_name or new_name == old_name:
            return
        try:
            self.profile_mgr.rename_profile(old_name, new_name)
        except ValueError as e:
            QMessageBox.warning(self, i18n.t(K.common.warning), str(e))
            return
        self.profile_renamed.emit(old_name, new_name)
        self._reload_table()

    def _delete_selected(self) -> None:
        i18n = self.i18n
        names = self._selected_names()
        if not names:
            return

        active = self.profile_mgr.get_active_profile()
        deletable = [n for n in names if n != active]
        if not deletable:
            QMessageBox.information(
                self, i18n.t(K.common.warning),
                i18n.t(K.profile_manager.cannot_delete_active),
            )
            return

        confirm = QMessageBox.question(
            self, i18n.t(K.company.delete_profile),
            i18n.t(K.profile_manager.delete_confirm).format(count=len(deletable), names="\n".join(deletable[:15])
                            + ("\n…" if len(deletable) > 15 else "")),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        errors: list[str] = []
        for name in deletable:
            try:
                self.profile_mgr.delete_profile(name)
            except Exception as e:
                logger.error(f"Could not delete profile '{name}': {e}")
                errors.append(f"{name}: {e}")

        skipped_active = len(names) - len(deletable)
        if skipped_active:
            errors.append(
                i18n.t(K.profile_manager.cannot_delete_active)
            )
        if errors:
            QMessageBox.warning(
                self, i18n.t(K.common.warning), "\n".join(errors)
            )

        self.profiles_changed.emit()
        self._reload_table()
