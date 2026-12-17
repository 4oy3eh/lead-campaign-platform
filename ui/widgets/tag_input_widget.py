"""Autocomplete tag-input widget for campaign filters.

Displays a QLineEdit with a live-search popup showing distinct values from the
database. Selected values are shown as removable chips. Each chip is a LIKE
pattern: exact values (e.g. ``München``) or wildcards (e.g. ``%Büro%``).

Usage::

    widget = TagInputWidget()
    widget.set_db(db_manager, "city")
    widget.tags_changed.connect(my_slot)
    tags = widget.get_tags()   # list[str] of LIKE patterns
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PyQt6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from controllers.companies_controller import CompaniesController

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)

# Columns that may be queried for autocomplete suggestions.
_ALLOWED_COLUMNS: frozenset[str] = frozenset({
    "city", "industry", "country", "source",
})


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

class _TagChip(QFrame):
    """A small removable chip displaying one selected tag value.

    Signals:
        remove_requested: Emitted with the tag string when × is clicked.
    """

    remove_requested = pyqtSignal(str)

    def __init__(self, tag: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._tag = tag
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet(
            "QFrame {"
            "  background-color: #1976D2;"
            "  border-radius: 10px;"
            "}"
        )
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(7, 2, 3, 2)
        layout.setSpacing(2)

        # Display text: wildcards shown with ≈ prefix so the user knows it's fuzzy
        if tag.startswith("%") and tag.endswith("%"):
            display = f"≈{tag[1:-1]}"
        else:
            display = tag

        lbl = QLabel(display)
        lbl.setStyleSheet(
            "color: white; font-size: 11px; background: transparent; border: none;"
        )
        lbl.setMaximumWidth(160)
        lbl.setWordWrap(False)
        layout.addWidget(lbl)

        self._remove_btn = QPushButton("×")
        self._remove_btn.setFixedSize(16, 16)
        self._remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._remove_btn.setStyleSheet(
            "QPushButton {"
            "  color: white; background: transparent; border: none;"
            "  font-size: 13px; font-weight: bold; padding: 0;"
            "}"
            "QPushButton:hover { color: #FFCDD2; }"
        )
        self._remove_btn.clicked.connect(lambda: self.remove_requested.emit(self._tag))
        layout.addWidget(self._remove_btn)

    def hide_remove_button(self) -> None:
        """Hide the × button so the tag cannot be removed (locked mode)."""
        self._remove_btn.setVisible(False)

    @property
    def tag(self) -> str:
        """The LIKE pattern this chip represents."""
        return self._tag


class _SuggestionPopup(QListWidget):
    """Floating suggestion list shown below the search input.

    Uses ``Qt.WindowType.Popup`` so it closes automatically on any outside
    click without stealing keyboard focus from the parent input.

    Signals:
        item_selected: Emitted with the raw item text when an item is clicked.
    """

    item_selected = pyqtSignal(str)

    # Sentinel prefix used for the "all matching" item
    _WILDCARD_PREFIX = "★ "

    def __init__(self) -> None:
        super().__init__(
            None,
        )
        self.setWindowFlags(
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setStyleSheet(
            "QListWidget {"
            "  border: 1px solid #3C6E9F;"
            "  background-color: #252526;"
            "  outline: none;"
            "}"
            "QListWidget::item {"
            "  color: #D4D4D4;"
            "  padding: 4px 10px;"
            "  font-size: 12px;"
            "}"
            "QListWidget::item:hover {"
            "  background-color: #2A4A6B;"
            "}"
            "QListWidget::item:selected {"
            "  background-color: #1976D2;"
            "  color: white;"
            "}"
        )
        self.itemClicked.connect(self._on_clicked)

    def populate(self, query: str, values: list[str]) -> None:
        """Fill the popup for the given *query* and DB *values*.

        The first item is always a wildcard ("all matching") option;
        subsequent items are the specific DB-matched values.
        """
        self.clear()
        if query:
            wildcard = QListWidgetItem(f"{self._WILDCARD_PREFIX}All matching '{query}'")
            wildcard.setForeground(Qt.GlobalColor.yellow)
            wildcard.setData(Qt.ItemDataRole.UserRole, ("wildcard", f"%{query}%"))
            self.addItem(wildcard)
        for val in values:
            item = QListWidgetItem(val)
            item.setData(Qt.ItemDataRole.UserRole, ("exact", val))
            self.addItem(item)
        # Fit height to content (max 8 rows visible)
        row_h = self.sizeHintForRow(0) if self.count() else 22
        self.setFixedHeight(min(self.count(), 8) * (row_h + 2) + 6)

    def show_below(self, widget: QWidget) -> None:
        """Position and show the popup directly below *widget*."""
        pos: QPoint = widget.mapToGlobal(QPoint(0, widget.height()))
        self.move(pos)
        self.setFixedWidth(max(widget.width(), 260))
        self.show()
        self.raise_()

    def _on_clicked(self, item: QListWidgetItem) -> None:
        data = item.data(Qt.ItemDataRole.UserRole)
        if data:
            _kind, value = data
            self.item_selected.emit(value)
        self.hide()


# ---------------------------------------------------------------------------
# Public widget
# ---------------------------------------------------------------------------

class TagInputWidget(QWidget):
    """Text input with live-search autocomplete and removable tag chips.

    The user types into a QLineEdit. After a 300 ms debounce the database is
    queried for distinct column values matching the typed text. A floating
    popup offers:

    - "★ All matching '…'" → adds wildcard tag ``%query%``
    - Specific values (e.g. ``München``) → adds that exact string as tag

    Selected tags are shown as chips below the input. Multiple tags for the
    same field are OR-ed in the SQL query.

    Signals:
        tags_changed: Emitted whenever the set of selected tags changes.
    """

    tags_changed = pyqtSignal()

    _DEBOUNCE_MS = 300

    def __init__(self, placeholder: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # Suggestions come through the controller; set_db() builds or swaps it.
        self._companies: CompaniesController | None = None
        self._column: str = ""
        self._tags: list[str] = []
        self._locked: bool = False

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(self._DEBOUNCE_MS)
        self._debounce.timeout.connect(self._fetch_suggestions)

        self._popup = _SuggestionPopup()
        self._popup.item_selected.connect(self._on_suggestion_selected)

        self._build_ui(placeholder)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_db(self, db: Database | None, column: str) -> None:
        """Attach a database backend and set the column to query for suggestions.

        Args:
            db: The connected ``Database`` (suggestions are read through a
                ``CompaniesController`` on it), or None for no suggestions.
            column: Column name — must be 'city' or 'industry'.

        Raises:
            ValueError: If *column* is not in the allowed whitelist.
        """
        if column not in _ALLOWED_COLUMNS:
            raise ValueError(f"Column '{column}' is not supported for autocomplete.")
        if db is None:
            self._companies = None  # no suggestions, as without a database
        elif self._companies is None:
            self._companies = CompaniesController(db)
        else:
            self._companies.set_db(db)
        self._column = column

    def get_tags(self) -> list[str]:
        """Return current LIKE-pattern tags.

        Returns:
            List of strings, e.g. ``['%Berlin%', 'München']``.
        """
        return list(self._tags)

    def set_tags(self, tags: list[str]) -> None:
        """Replace the current tags and redraw chips.

        Args:
            tags: List of LIKE patterns to restore.
        """
        self._tags = list(tags)
        self._rebuild_chips()

    def set_locked(self, locked: bool) -> None:
        """Lock or unlock the widget.

        When locked:
        - The text input is disabled (no new tags can be typed)
        - All × buttons on existing chips are hidden (tags cannot be removed)
        - Future chips created by _rebuild_chips() will also have × hidden

        Args:
            locked: True to lock, False to restore full interactivity.
        """
        self._locked = locked
        self._input.setEnabled(not locked)
        self._rebuild_chips()

    def clear_tags(self) -> None:
        """Remove all tags without emitting tags_changed."""
        self._tags = []
        self._rebuild_chips()

    def setPlaceholderText(self, text: str) -> None:
        """Delegate placeholder text to the internal QLineEdit."""
        self._input.setPlaceholderText(text)

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_ui(self, placeholder: str) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(3)

        # ── Search input ──────────────────────────────────────────────
        self._input = QLineEdit()
        self._input.setPlaceholderText(placeholder)
        self._input.textChanged.connect(self._on_text_changed)
        self._input.returnPressed.connect(self._on_return_pressed)
        self._input.installEventFilter(self)
        outer.addWidget(self._input)

        # ── Chips scroll area ─────────────────────────────────────────
        self._chips_scroll = QScrollArea()
        self._chips_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._chips_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._chips_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._chips_scroll.setFixedHeight(30)
        self._chips_scroll.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self._chips_scroll.setWidgetResizable(True)

        self._chips_container = QWidget()
        self._chips_layout = QHBoxLayout(self._chips_container)
        self._chips_layout.setContentsMargins(0, 0, 0, 0)
        self._chips_layout.setSpacing(4)
        self._chips_layout.addStretch()

        self._chips_scroll.setWidget(self._chips_container)
        self._chips_scroll.setVisible(False)  # hidden until first tag added
        outer.addWidget(self._chips_scroll)

    def _rebuild_chips(self) -> None:
        """Recreate all chip widgets from ``self._tags``."""
        # Remove all chips (keep the trailing stretch at index -1)
        while self._chips_layout.count() > 1:
            item = self._chips_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        for tag in self._tags:
            chip = _TagChip(tag, self._chips_container)
            if self._locked:
                chip.hide_remove_button()
            else:
                chip.remove_requested.connect(self._remove_tag)
            self._chips_layout.insertWidget(self._chips_layout.count() - 1, chip)

        self._chips_scroll.setVisible(bool(self._tags))

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """Close popup on focus loss or Escape; keep input always focused."""
        if obj is self._input:
            etype = event.type()
            if etype == QEvent.Type.FocusOut:
                # Small delay so a popup item click registers before hiding.
                QTimer.singleShot(150, self._popup.hide)
            elif etype == QEvent.Type.KeyPress:
                # QKeyEvent.key() is safe to call here — type narrowed by etype check.
                if event.key() == Qt.Key.Key_Escape:  # type: ignore[attr-defined]
                    self._popup.hide()
                    return True
        return super().eventFilter(obj, event)

    def _on_text_changed(self, text: str) -> None:
        if not text.strip():
            self._popup.hide()
            self._debounce.stop()
            return
        self._debounce.start()

    def _fetch_suggestions(self) -> None:
        """Query the DB and populate the popup (called after debounce fires)."""
        query = self._input.text().strip()
        if not query:
            self._popup.hide()
            return

        values: list[str] = []
        if self._companies is not None and self._column:
            try:
                values = self._companies.get_distinct_values(
                    self._column, f"%{query}%", limit=12
                )
            except Exception as exc:
                logger.error(f"TagInputWidget suggestion query failed: {exc}")

        self._popup.populate(query, values)
        if self._popup.count():
            self._popup.show_below(self._input)
        else:
            self._popup.hide()

    def _on_suggestion_selected(self, value: str) -> None:
        """Handle popup selection — value is already a LIKE pattern or exact string."""
        self._add_tag(value)
        self._input.clear()
        self._popup.hide()

    def _on_return_pressed(self) -> None:
        """Add the current input as a wildcard tag when Enter is pressed."""
        query = self._input.text().strip()
        if query:
            self._add_tag(f"%{query}%")
            self._input.clear()
        self._popup.hide()

    def _add_tag(self, tag: str) -> None:
        if self._locked:
            return
        if tag and tag not in self._tags:
            self._tags.append(tag)
            self._rebuild_chips()
            self.tags_changed.emit()

    def _remove_tag(self, tag: str) -> None:
        if self._locked:
            return
        if tag in self._tags:
            self._tags.remove(tag)
            self._rebuild_chips()
            self.tags_changed.emit()
