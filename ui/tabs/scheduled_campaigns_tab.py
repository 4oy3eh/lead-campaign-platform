"""ScheduledCampaignsTab — overview of all scheduled campaigns and followups.

Independent of the active profile — shows campaigns from all profiles.
Each row is color-coded by profile.  Followup rows are distinguished by a
teal background and a ↩ prefix in the name column.

Every cell sorts by a key (``row_sort_keys``), not by its text: the date
chronologically with the start time as tie-break, counts as numbers, status
by meaning, names German-alphabetically with a followup right after its
campaign; a blank "—" stays at the bottom either way. Opens by date, soonest
first.

Signals emitted to MainWindow:
    cancel_campaign_requested(int)      — campaign_id to cancel
    view_detail_requested(int)          — open ScheduleDetailDialog for campaign
    reschedule_requested(int)           — open RescheduleDialog for campaign
    cancel_followup_requested(int)      — followup_id to cancel
    reschedule_followup_requested(int)  — followup_id to reschedule
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from workers.campaign_exporter import CampaignExportWorker
from workers.worker_base import wait_and_release

from shared.i18n import get_i18n
from shared.i18n_keys import K
i18n = get_i18n()

if TYPE_CHECKING:
    from controllers.scheduled_campaign_controller import ScheduledCampaignController
    from controllers.scheduled_followup_controller import ScheduledFollowupController

logger = logging.getLogger(__name__)

# Columns
_COL_ID = 0
_COL_NAME = 1
_COL_PROFILE = 2
_COL_DATE = 3
_COL_TIME = 4
_COL_STATUS = 5
_COL_TOTAL = 6
_COL_SENT = 7
_COL_ACTIONS = 8

# Palette for profile coloring (cycles if >6 profiles)
_PROFILE_COLORS = [
    "#3A5F8A",  # blue
    "#5A7A3A",  # green
    "#7A4A5A",  # plum
    "#7A6A3A",  # olive
    "#3A6A7A",  # teal
    "#7A3A3A",  # brick
]

_STATUS_COLORS = {
    "pending": "#CCCC55",
    "running": "#55CC55",
    "completed": "#888888",
    "timed_out": "#CC8800",
    "missed": "#CC4444",
    "cancelled": "#666666",
    "rescheduled": "#5588CC",
    "failed": "#CC4444",
    "queued": "#FFB84D",
}

# Followup rows keep the profile color identity but are darkened so the row
# is still visibly distinct from the parent campaign row.
_FOLLOWUP_FG = "#FFFFFF"

# The View filter. "Active" is what is still going to run or is running now;
# a row whose moment has passed without it (missed / timed out / failed) is
# not active, it is waiting for a Reschedule - so it has a view of its own
# instead of crowding the active list.
VIEW_ACTIVE = "active"
VIEW_FUTURE_FOLLOWUPS = "future_followups"
VIEW_ATTENTION = "attention"
VIEW_ALL = "normal"
VIEW_TEST = "test"

_ACTIVE_STATUSES = {"pending", "running"}
_ATTENTION_STATUSES = {"missed", "timed_out", "failed"}


def in_view(view: str, status: str, is_test: bool, is_followup: bool) -> bool:
    """Does a row with this status belong in *view*?

    Args:
        view:        One of the ``VIEW_*`` values.
        status:      The row's DB status (a queued campaign is 'pending').
        is_test:     Test campaign, or a followup of one.
        is_followup: The row is a scheduled followup, not a campaign.

    Returns:
        True when the row is shown.
    """
    if view == VIEW_TEST:
        return is_test
    if is_test:
        return False
    if view == VIEW_ACTIVE:
        return status in _ACTIVE_STATUSES
    if view == VIEW_FUTURE_FOLLOWUPS:
        # Exactly what "Delete all scheduled follow-ups" in Settings removes.
        return is_followup and status == "pending"
    if view == VIEW_ATTENTION:
        return status in _ATTENTION_STATUSES
    return True  # VIEW_ALL: every non-test row


# Sorting. Every cell carries a key under _SORT_ROLE and is compared by it, not
# by its text: the date is shown as DD.MM.YYYY, which as text sorts by day
# first, and the counts would sort "118" before "9".
_SORT_ROLE = Qt.ItemDataRole.UserRole + 1

# Status by meaning, not alphabet: what is happening, then what is coming, then
# what needs a Reschedule, then history.
_STATUS_RANK = {
    "running": 0, "queued": 1, "pending": 2,
    "missed": 3, "failed": 4, "timed_out": 5,
    "completed": 6, "rescheduled": 7, "cancelled": 8,
}


def _text_key(text: str) -> str:
    """Case-blind German dictionary order (DIN 5007-1: ä = a, ß = ss)."""
    folded = (text or "").casefold()
    for umlaut, base in (("ä", "a"), ("ö", "o"), ("ü", "u")):
        folded = folded.replace(umlaut, base)
    return folded


def row_sort_keys(
    row: dict,
    *,
    is_followup: bool,
    base_name: str,
    status: str,
    total: int | None,
    sent: int | None,
) -> dict[int, tuple]:
    """The sort key of every visible column of one row.

    Each key ends in the row's moment (date, start time, campaign before
    followup, id), so rows that tie on the column itself stay in date order.
    A key whose first element is None is a blank cell ("—"), which
    :class:`_SortItem` keeps at the bottom in both directions.

    Args:
        row:         The campaign or followup dict from the DB.
        is_followup: The row is a scheduled followup.
        base_name:   The campaign name - for a followup its parent's, so
                     sorting by Name puts a followup right after its campaign.
        status:      The status as shown (a queued campaign is 'queued').
        total:       The Total cell's number, None when it shows "—".
        sent:        The Sent cell's number, None when it shows "—".

    Returns:
        Column index -> sort key.
    """
    day = str(row.get("scheduled_date") or "")[:10]
    start = str(row.get("time_start") or "")[:5]
    try:
        row_id = int(row.get("id") or 0)
    except (TypeError, ValueError):
        row_id = 0
    kind = 1 if is_followup else 0
    when = (day, start, kind, row_id)
    return {
        _COL_NAME: (_text_key(base_name), kind, *when),
        _COL_PROFILE: (_text_key(row.get("profile_name") or ""), *when),
        _COL_DATE: (day or None, start, kind, row_id),
        _COL_TIME: (start or None, day, kind, row_id),
        _COL_STATUS: (_STATUS_RANK.get(status, len(_STATUS_RANK)), *when),
        _COL_TOTAL: (total, *when),
        _COL_SENT: (sent, *when),
    }


class _SortItem(QTableWidgetItem):
    """A cell that sorts by its _SORT_ROLE key instead of its text."""

    def __lt__(self, other: QTableWidgetItem) -> bool:
        mine = self.data(_SORT_ROLE)
        theirs = other.data(_SORT_ROLE)
        if mine is None or theirs is None:
            return super().__lt__(other)
        mine_blank, theirs_blank = mine[0] is None, theirs[0] is None
        if mine_blank != theirs_blank:
            # A blank cell ("—") goes to the bottom whichever way the column
            # is sorted; Qt sorts descending by asking the same question the
            # other way round, so the answer has to depend on the order.
            table = self.tableWidget()
            ascending = table is None or (
                table.horizontalHeader().sortIndicatorOrder()
                == Qt.SortOrder.AscendingOrder
            )
            return theirs_blank if ascending else mine_blank
        return mine < theirs


def _followup_tint(profile_color: str) -> QColor:
    """Return a darker shade of the profile color for followup rows.

    Keeps hue + saturation so the profile is still recognizable, but drops
    value so the row visually reads as a subordinate/followup entry.
    """
    base = QColor(profile_color)
    h, s, v, _ = base.getHsv()
    v = max(30, int(v * 0.55))
    return QColor.fromHsv(h if h >= 0 else 0, s, v)


class ScheduledCampaignsTab(QWidget):
    """Tab that lists all scheduled campaigns and followups.

    Args:
        controller:         ScheduledCampaignController instance.
        followup_controller: ScheduledFollowupController instance (optional).
        parent: Parent widget.
    """

    cancel_campaign_requested = pyqtSignal(int)
    view_detail_requested = pyqtSignal(int)
    reschedule_requested = pyqtSignal(int)
    release_test_requested = pyqtSignal(int)
    cancel_followup_requested = pyqtSignal(int)
    reschedule_followup_requested = pyqtSignal(int)

    def __init__(
        self,
        controller: "ScheduledCampaignController",
        followup_controller: "ScheduledFollowupController | None" = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ctrl = controller
        self._followup_ctrl = followup_controller
        self._export_worker: CampaignExportWorker | None = None
        self._profile_color_map: dict[str, str] = {}
        self._campaigns: list[dict] = []
        self._followups: list[dict] = []
        # Scheduled campaign ids currently held in the launcher's per-profile
        # queue — shown as 'queued' instead of 'pending'.
        self._queued_ids: set[int] = set()
        self._build_ui()
        self.refresh()
        # Auto-refresh: statuses change without user action (scheduler poll
        # marks missed/timed_out, workers complete, other PCs write to the
        # shared DB). Poll every 30 s while the tab is visible; refresh()
        # skips the redraw when nothing actually changed.
        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(30_000)
        self._auto_timer.timeout.connect(self._auto_refresh)
        self._auto_timer.start()

    # -------------------------------------------------------------------------
    # UI
    # -------------------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # ── Filter bar ────────────────────────────────────────────────────────
        filter_bar = QHBoxLayout()

        filter_bar.addWidget(QLabel(i18n.t(K.scheduled_tab.filter_status)))
        self._status_filter = QComboBox()
        self._status_filter.addItem(i18n.t(K.scheduled_tab.filter_all), None)
        for s in ("pending", "running", "completed", "timed_out", "missed", "failed",
                  "cancelled", "rescheduled"):
            self._status_filter.addItem(s, s)
        self._status_filter.currentIndexChanged.connect(self._apply_filter)
        filter_bar.addWidget(self._status_filter)

        filter_bar.addSpacing(16)
        filter_bar.addWidget(QLabel(i18n.t(K.scheduled_tab.filter_profile)))
        self._profile_filter = QComboBox()
        self._profile_filter.addItem(i18n.t(K.scheduled_tab.filter_all), None)
        self._profile_filter.currentIndexChanged.connect(self._apply_filter)
        filter_bar.addWidget(self._profile_filter)

        filter_bar.addSpacing(16)
        filter_bar.addWidget(QLabel(i18n.t(K.scheduled_tab.filter_view)))
        self._tag_filter = QComboBox()
        for key, view in (
            (K.scheduled_tab.filter_view_active, VIEW_ACTIVE),
            (K.scheduled_tab.filter_view_future_followups, VIEW_FUTURE_FOLLOWUPS),
            (K.scheduled_tab.filter_view_attention, VIEW_ATTENTION),
            (K.scheduled_tab.filter_view_all, VIEW_ALL),
            (K.scheduled_tab.filter_view_test, VIEW_TEST),
        ):
            self._tag_filter.addItem(i18n.t(key), view)
        self._tag_filter.currentIndexChanged.connect(self._apply_filter)
        filter_bar.addWidget(self._tag_filter)

        filter_bar.addStretch()

        self._refresh_btn = QPushButton(i18n.t(K.scheduled_tab.btn_refresh))
        self._refresh_btn.clicked.connect(self.refresh)
        filter_bar.addWidget(self._refresh_btn)

        layout.addLayout(filter_bar)

        # ── Table ─────────────────────────────────────────────────────────────
        self._table = QTableWidget(0, 9)
        self._table.setHorizontalHeaderLabels([
            "ID",
            i18n.t(K.scheduled_tab.col_name),
            i18n.t(K.scheduled_tab.col_profile),
            i18n.t(K.scheduled_tab.col_date),
            i18n.t(K.scheduled_tab.col_time),
            i18n.t(K.scheduled_tab.col_status),
            i18n.t(K.scheduled_tab.col_total),
            i18n.t(K.scheduled_tab.col_sent),
            i18n.t(K.scheduled_tab.col_actions),
        ])
        self._table.setColumnHidden(_COL_ID, True)
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_NAME, QHeaderView.ResizeMode.Stretch
        )
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setAlternatingRowColors(False)
        self._table.verticalHeader().setVisible(False)
        # Opens sorted by date, soonest first. Without this Qt sorts by
        # section 0 - the hidden ID column, as text, descending - which put
        # every followup above every campaign in no visible order. The
        # header keeps a sort the user clicks across every redraw.
        self._sort_column = _COL_DATE
        self._sort_order = Qt.SortOrder.AscendingOrder
        header = self._table.horizontalHeader()
        header.setSortIndicator(self._sort_column, self._sort_order)
        header.sortIndicatorChanged.connect(self._on_sort_indicator_changed)
        self._table.setSortingEnabled(True)
        layout.addWidget(self._table)

    def _on_sort_indicator_changed(self, column: int, order: Qt.SortOrder) -> None:
        """[Signal: sortIndicatorChanged] Remember the sort, refuse Actions.

        The Actions column holds buttons and nothing to order by, so a click on
        it puts the previous sort back - once Qt has finished handling the
        click, because the view sorts from the same signal.
        """
        if column in (_COL_ID, _COL_ACTIONS):
            QTimer.singleShot(
                0, lambda: self._table.sortByColumn(self._sort_column, self._sort_order)
            )
            return
        self._sort_column, self._sort_order = column, order

    # -------------------------------------------------------------------------
    # Data loading
    # -------------------------------------------------------------------------

    def refresh(self) -> None:
        """Reload all campaigns and followups from DB and redraw the table."""
        self._campaigns = self._ctrl.get_all()
        if self._followup_ctrl:
            self._followups = self._followup_ctrl.get_all()
        else:
            self._followups = []
        self._rebuild_profile_filter()
        self._apply_filter()

    def _auto_refresh(self) -> None:
        """Timer tick: reload from DB, redraw only when something changed.

        Skipping the redraw on identical data keeps selection/scroll intact
        while the tab silently tracks status transitions (running/completed/
        missed/timed_out — including writes from other PCs).
        """
        if not self.isVisible():
            return
        try:
            campaigns = self._ctrl.get_all()
            followups = self._followup_ctrl.get_all() if self._followup_ctrl else []
        except Exception:
            return  # DB busy/reconnecting — try again next tick
        if campaigns == self._campaigns and followups == self._followups:
            return
        self._campaigns = campaigns
        self._followups = followups
        self._rebuild_profile_filter()
        self._apply_filter()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        """Refresh when the user opens the tab so statuses are current."""
        super().showEvent(event)
        self._auto_refresh()

    def set_queued_ids(self, ids: "set[int]") -> None:
        """Mark campaigns waiting in the launcher queue (shown as 'queued')."""
        ids = set(ids)
        if ids != self._queued_ids:
            self._queued_ids = ids
            self._apply_filter()

    def _rebuild_profile_filter(self) -> None:
        # Followups too: a manual followup's profile may have no campaign here.
        profiles = sorted({
            r.get("profile_name", "")
            for r in (*self._campaigns, *self._followups)
            if r.get("profile_name")
        })
        current = self._profile_filter.currentData()
        self._profile_filter.blockSignals(True)
        self._profile_filter.clear()
        self._profile_filter.addItem(i18n.t(K.scheduled_tab.filter_all), None)
        for p in profiles:
            self._profile_filter.addItem(p, p)
        # Restore selection if still valid
        idx = self._profile_filter.findData(current)
        self._profile_filter.setCurrentIndex(max(0, idx))
        self._profile_filter.blockSignals(False)

    def _apply_filter(self) -> None:
        status_val = self._status_filter.currentData()
        profile_val = self._profile_filter.currentData()
        view = self._tag_filter.currentData()  # one of the VIEW_* values

        # Followups inherit their parent campaign's test flag via campaign_id.
        test_campaign_ids = {c["id"] for c in self._campaigns if c.get("is_test")}

        filtered_campaigns = [
            c for c in self._campaigns
            if in_view(view, c.get("status", ""), bool(c.get("is_test")), False)
        ]
        if status_val:
            filtered_campaigns = [c for c in filtered_campaigns if c.get("status") == status_val]
        if profile_val:
            filtered_campaigns = [c for c in filtered_campaigns if c.get("profile_name") == profile_val]

        filtered_followups = [
            f for f in self._followups
            if in_view(
                view, f.get("status", ""),
                f.get("campaign_id") in test_campaign_ids, True,
            )
        ]
        if status_val:
            filtered_followups = [f for f in filtered_followups if f.get("status") == status_val]
        if profile_val:
            filtered_followups = [f for f in filtered_followups if f.get("profile_name") == profile_val]

        self._populate_table(filtered_campaigns, filtered_followups)

    # -------------------------------------------------------------------------
    # Table population
    # -------------------------------------------------------------------------

    def _populate_table(
        self,
        campaigns: list[dict],
        followups: list[dict] | None = None,
    ) -> None:
        self._table.setSortingEnabled(False)
        self._table.setRowCount(0)

        # --- campaign rows ---
        for row_idx, c in enumerate(campaigns):
            self._table.insertRow(row_idx)
            cid = c.get("id", 0)
            profile_name = c.get("profile_name", "")
            status = c.get("status", "")

            bg_color = QColor(self._profile_color(profile_name))
            # A pending campaign held in the launcher queue shows as 'queued'.
            display_status = (
                "queued" if (status == "pending" and cid in self._queued_ids)
                else status
            )
            # The DB columns are company_count / sent_count; the names read
            # here before never existed, so both columns showed 0 for every row.
            total = int(c.get("company_count") or 0)
            sent = int(c.get("sent_count") or 0)
            keys = row_sort_keys(
                c, is_followup=False, base_name=c.get("name", ""),
                status=display_status, total=total, sent=sent,
            )

            def _item(text: str, col: int, bg=bg_color, keys=keys) -> QTableWidgetItem:
                it = _SortItem(str(text))
                it.setBackground(bg)
                it.setForeground(QColor("#FFFFFF"))
                if col in keys:
                    it.setData(_SORT_ROLE, keys[col])
                return it

            self._table.setItem(row_idx, _COL_ID, _item(cid, _COL_ID))
            self._table.setItem(row_idx, _COL_NAME, _item(c.get("name", ""), _COL_NAME))
            self._table.setItem(row_idx, _COL_PROFILE, _item(profile_name, _COL_PROFILE))
            self._table.setItem(
                row_idx, _COL_DATE,
                _item(self._fmt_date(c.get("scheduled_date", "")), _COL_DATE),
            )
            time_str = f"{c.get('time_start', '')}–{c.get('time_end', '')}"
            self._table.setItem(row_idx, _COL_TIME, _item(time_str, _COL_TIME))
            status_item = _item(display_status, _COL_STATUS)
            status_item.setForeground(
                QColor(_STATUS_COLORS.get(display_status, "#CCCCCC"))
            )
            self._table.setItem(row_idx, _COL_STATUS, status_item)
            self._table.setItem(row_idx, _COL_TOTAL, _item(total, _COL_TOTAL))
            self._table.setItem(row_idx, _COL_SENT, _item(sent, _COL_SENT))
            self._table.setCellWidget(
                row_idx, _COL_ACTIONS,
                self._build_actions(cid, status, bool(c.get("is_test"))),
            )

        # --- followup rows ---
        fu_fg = QColor(_FOLLOWUP_FG)
        # Resolve followup names from the parent campaign (the first-email
        # batch). Built from the full campaign list — not the filtered subset —
        # so a followup still shows its name when its campaign is filtered out.
        campaign_names = {c.get("id"): c.get("name", "") for c in self._campaigns}
        base = len(campaigns)
        for i, fu in enumerate(followups or []):
            row_idx = base + i
            self._table.insertRow(row_idx)
            fid = fu.get("id", 0)
            profile_name = fu.get("profile_name", "")
            status = fu.get("status", "")
            campaign_id = fu.get("campaign_id")

            # Tint the profile color instead of using a fixed teal so the
            # profile identity is still visible on followup rows.
            fu_bg = _followup_tint(self._profile_color(profile_name))

            if campaign_id:
                base_name = campaign_names.get(campaign_id) or i18n.t(
                    K.scheduled_tab.followup_campaign_fallback,
                    id=campaign_id,
                )
                name = i18n.t(K.scheduled_tab.followup_name, name=base_name)
            else:
                name = i18n.t(K.scheduled_tab.followup_name_manual)
                base_name = name
            sent = int(fu.get("sent_count") or 0) or None  # None shows "—"
            keys = row_sort_keys(
                fu, is_followup=True, base_name=base_name,
                status=status, total=None, sent=sent,
            )

            def _fu_item(text: str, col: int, bg=fu_bg, keys=keys) -> QTableWidgetItem:
                it = _SortItem(str(text))
                it.setBackground(bg)
                it.setForeground(fu_fg)
                if col in keys:
                    it.setData(_SORT_ROLE, keys[col])
                return it

            # The hidden ID column prefixes 'f' to tell followups from campaigns
            self._table.setItem(row_idx, _COL_ID, _fu_item(f"f{fid}", _COL_ID))
            self._table.setItem(row_idx, _COL_NAME, _fu_item(name, _COL_NAME))
            self._table.setItem(row_idx, _COL_PROFILE, _fu_item(profile_name, _COL_PROFILE))
            self._table.setItem(
                row_idx, _COL_DATE,
                _fu_item(self._fmt_date(fu.get("scheduled_date", "")), _COL_DATE),
            )
            self._table.setItem(
                row_idx, _COL_TIME, _fu_item(fu.get("time_start") or "—", _COL_TIME)
            )
            # A failed followup says why (e.g. reply mailbox not set up), so
            # the user knows what to fix before pressing Reschedule.
            last_error = fu.get("last_error") or ""
            status_item = _fu_item(f"{status} ⚠" if last_error else status, _COL_STATUS)
            status_item.setForeground(QColor(_STATUS_COLORS.get(status, "#CCCCCC")))
            if last_error:
                status_item.setToolTip(last_error)
            self._table.setItem(row_idx, _COL_STATUS, status_item)
            self._table.setItem(row_idx, _COL_TOTAL, _fu_item("—", _COL_TOTAL))
            self._table.setItem(
                row_idx, _COL_SENT, _fu_item(sent if sent is not None else "—", _COL_SENT)
            )
            self._table.setCellWidget(row_idx, _COL_ACTIONS, self._build_followup_actions(fid, status))

        self._table.setSortingEnabled(True)
        self._table.resizeColumnsToContents()
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_NAME, QHeaderView.ResizeMode.Stretch
        )

    def _build_actions(self, campaign_id: int, status: str, is_test: bool = False) -> QWidget:
        w = QWidget()
        hb = QHBoxLayout(w)
        hb.setContentsMargins(2, 2, 2, 2)
        hb.setSpacing(4)

        # Detail button — always available
        btn_detail = QPushButton(i18n.t(K.scheduled_tab.btn_detail))
        btn_detail.setMaximumWidth(70)
        btn_detail.clicked.connect(lambda _, cid=campaign_id: self.view_detail_requested.emit(cid))
        hb.addWidget(btn_detail)

        if status in ("pending",):
            btn_export = QPushButton(i18n.t(K.scheduled_tab.btn_export_csv))
            btn_export.setMaximumWidth(50)
            btn_export.setToolTip(i18n.t(K.scheduled_tab.btn_export_csv_tooltip))
            btn_export.clicked.connect(lambda _, cid=campaign_id: self._on_export_csv(cid))
            hb.addWidget(btn_export)

            btn_cancel = QPushButton(i18n.t(K.scheduled_tab.btn_cancel))
            btn_cancel.setMaximumWidth(70)
            btn_cancel.clicked.connect(lambda _, cid=campaign_id: self._on_cancel(cid))
            hb.addWidget(btn_cancel)

        if status in ("timed_out", "missed", "completed"):
            btn_resched = QPushButton(i18n.t(K.scheduled_tab.btn_reschedule))
            btn_resched.setMaximumWidth(90)
            btn_resched.clicked.connect(
                lambda _, cid=campaign_id: self.reschedule_requested.emit(cid)
            )
            hb.addWidget(btn_resched)

        # Test campaigns: allow full undo (delete emails_sent + release) in
        # any non-running state, including completed.
        if is_test and status != "running":
            btn_release = QPushButton(i18n.t(K.scheduled_tab.btn_release_test))
            btn_release.setMaximumWidth(80)
            btn_release.setToolTip(i18n.t(K.scheduled_tab.btn_release_test_tooltip))
            btn_release.clicked.connect(
                lambda _, cid=campaign_id: self._on_release_test(cid)
            )
            hb.addWidget(btn_release)

        hb.addStretch()
        return w

    def _build_followup_actions(self, followup_id: int, status: str) -> QWidget:
        w = QWidget()
        hb = QHBoxLayout(w)
        hb.setContentsMargins(2, 2, 2, 2)
        hb.setSpacing(4)

        # Detail — always available: lists the firms this followup will email
        # and lets the user remove some before it runs.
        btn_detail = QPushButton(i18n.t(K.scheduled_tab.btn_detail))
        btn_detail.setMaximumWidth(70)
        btn_detail.clicked.connect(
            lambda _, fid=followup_id: self._on_followup_detail(fid)
        )
        hb.addWidget(btn_detail)

        # Reschedule also re-activates missed/failed followups (retry)
        if status in ("pending", "missed", "failed"):
            btn_resched = QPushButton(i18n.t(K.scheduled_tab.btn_reschedule))
            btn_resched.setMaximumWidth(90)
            btn_resched.clicked.connect(
                lambda _, fid=followup_id: self._on_reschedule_followup(fid)
            )
            hb.addWidget(btn_resched)

        # Cancel closes a followup for good. Besides a pending one it also takes
        # missed and failed: those never fire on their own - only Reschedule
        # revives them - but a user who is done with them wants to see that in
        # the table rather than remember which red rows are harmless.
        if status in ("pending", "missed", "failed"):
            btn_cancel = QPushButton(i18n.t(K.scheduled_tab.btn_cancel))
            btn_cancel.setMaximumWidth(70)
            btn_cancel.clicked.connect(
                lambda _, fid=followup_id: self._on_cancel_followup(fid)
            )
            hb.addWidget(btn_cancel)

        hb.addStretch()
        return w

    # -------------------------------------------------------------------------
    # Actions
    # -------------------------------------------------------------------------

    def _on_cancel(self, campaign_id: int) -> None:
        reply = QMessageBox.question(
            self,
            i18n.t(K.scheduled_tab.cancel_confirm_title),
            i18n.t(K.scheduled_tab.cancel_confirm_body),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.cancel_campaign_requested.emit(campaign_id)
            self.refresh()

    def _on_release_test(self, campaign_id: int) -> None:
        reply = QMessageBox.question(
            self,
            i18n.t(K.scheduled_tab.release_test_confirm_title),
            i18n.t(K.scheduled_tab.release_test_confirm_body),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.release_test_requested.emit(campaign_id)
            self.refresh()

    def _on_cancel_followup(self, followup_id: int) -> None:
        reply = QMessageBox.question(
            self,
            i18n.t(K.scheduled_tab.cancel_confirm_title),
            i18n.t(K.scheduled_tab.followup_cancel_confirm_body),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.cancel_followup_requested.emit(followup_id)
            self.refresh()

    def _on_followup_detail(self, followup_id: int) -> None:
        """Open the followup detail dialog (firm list + manual removal)."""
        if not self._followup_ctrl:
            return
        from ui.dialogs.followup_detail_dialog import FollowupDetailDialog

        dlg = FollowupDetailDialog(self._followup_ctrl, followup_id, parent=self)
        dlg.exec()
        # Removals change membership/counts — refresh the overview afterwards.
        self.refresh()

    def _on_reschedule_followup(self, followup_id: int) -> None:
        """Open a date + time + delay dialog to change the followup schedule."""
        from PyQt6.QtCore import QDate, QTime
        from PyQt6.QtWidgets import QSpinBox, QTimeEdit as _QTimeEdit

        existing = self._followup_ctrl.get_by_id(followup_id) if self._followup_ctrl else {}
        existing = existing or {}

        dlg = QDialog(self)
        dlg.setWindowTitle(i18n.t(K.scheduled_tab.followup_reschedule_title))
        dlg.setMinimumWidth(320)
        dlg_layout = QVBoxLayout(dlg)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        date_edit = QDateEdit()
        date_edit.setCalendarPopup(True)
        date_edit.setMinimumDate(QDate.currentDate())
        existing_date = existing.get("scheduled_date", "")
        if existing_date:
            try:
                y, mo, d = existing_date.split("-")
                date_edit.setDate(QDate(int(y), int(mo), int(d)))
            except Exception:
                date_edit.setDate(QDate.currentDate().addDays(1))
        else:
            date_edit.setDate(QDate.currentDate().addDays(1))
        form.addRow(i18n.t(K.followup.schedule_dialog_label), date_edit)

        time_edit = _QTimeEdit()
        time_edit.setDisplayFormat("HH:mm")
        existing_time = existing.get("time_start") or ""
        if existing_time:
            try:
                hh, mm = existing_time.split(":")
                time_edit.setTime(QTime(int(hh), int(mm)))
            except Exception:
                time_edit.setTime(QTime(9, 0))
        else:
            time_edit.setTime(QTime(9, 0))
        form.addRow(i18n.t(K.followup.schedule_time_label), time_edit)

        delay_spin = QSpinBox()
        delay_spin.setMinimum(0)
        delay_spin.setMaximum(3600)
        # Only an unset delay falls back: 0 is a value the user chose.
        stored_delay = existing.get("delay_seconds")
        delay_spin.setValue(120 if stored_delay is None else int(stored_delay))
        delay_spin.setSuffix(i18n.t(K.followup.schedule_delay_suffix))
        form.addRow(i18n.t(K.followup.schedule_delay_label), delay_spin)

        dlg_layout.addLayout(form)
        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        dlg_layout.addWidget(btns)

        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_date = date_edit.date().toString("yyyy-MM-dd")
            qt = time_edit.time()
            new_time = f"{qt.hour():02d}:{qt.minute():02d}"
            new_delay = delay_spin.value()
            if self._followup_ctrl:
                self._followup_ctrl.reschedule(
                    followup_id, new_date, new_time=new_time, delay_seconds=new_delay
                )
            self.refresh()

    def _on_export_csv(self, campaign_id: int) -> None:
        """Export reserved companies for a pending campaign to CSV."""
        campaign = self._ctrl.get_by_id(campaign_id)
        if not campaign:
            return

        safe_name = campaign.get("name", "kampagne").replace(" ", "_")
        date_str = campaign.get("scheduled_date", "")
        default_name = f"{safe_name}_{date_str}.csv"

        filepath, _ = QFileDialog.getSaveFileName(
            self,
            i18n.t(K.scheduled_tab.export_dialog_title),
            default_name,
            "CSV (*.csv)",
        )
        if not filepath:
            return

        progress = QProgressDialog(
            i18n.t(K.scheduled_tab.export_progress),
            None,
            0,
            0,
            self,
        )
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.show()

        self._export_worker = CampaignExportWorker(
            self._ctrl.companies_detail_reader(), campaign_id, filepath
        )
        self._export_worker.export_finished.connect(
            lambda count: self._on_export_done(count, filepath, progress)
        )
        self._export_worker.error.connect(
            lambda msg: self._on_export_error(msg, progress)
        )
        # Release the worker reference only after the QThread has truly stopped.
        wait_and_release(
            self._export_worker,
            on_released=lambda: setattr(self, "_export_worker", None),
        )
        self._export_worker.start()

    def is_exporting(self) -> bool:
        """True while a CSV export of this tab runs."""
        return self._export_worker is not None and self._export_worker.isRunning()

    def _on_export_done(
        self, count: int, filepath: str, progress: QProgressDialog
    ) -> None:
        progress.close()
        QMessageBox.information(
            self,
            i18n.t(K.scheduled_tab.export_success_title),
            i18n.t(K.scheduled_tab.export_success_body, count=count, filepath=filepath),
        )

    def _on_export_error(self, message: str, progress: QProgressDialog) -> None:
        progress.close()
        QMessageBox.critical(
            self,
            i18n.t(K.scheduled_tab.export_error_title),
            message,
        )

    # -------------------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------------------

    def _profile_color(self, profile_name: str) -> str:
        if profile_name not in self._profile_color_map:
            idx = len(self._profile_color_map) % len(_PROFILE_COLORS)
            self._profile_color_map[profile_name] = _PROFILE_COLORS[idx]
        return self._profile_color_map[profile_name]

    @staticmethod
    def _fmt_date(iso: str) -> str:
        """Convert 'YYYY-MM-DD' → 'DD.MM.YYYY'."""
        try:
            y, m, d = iso.split("-")
            return f"{d}.{m}.{y}"
        except Exception:
            return iso
