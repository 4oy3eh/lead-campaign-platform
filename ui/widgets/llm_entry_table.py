"""The AI entry list of Settings ▸ KI: an ordered table of provider, key and model.

Each row is one entry of ``llm.entries``: provider, API key, model and the
user's label; the AI uses entry 1 first and the next ones in order (see
``shared.llm.failover``). The table only edits a working copy: the Settings
tab checks it with :meth:`LlmEntryTable.problem` and writes it with
:meth:`LlmEntryTable.entries` when the user saves.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable

from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from shared.app_config import LlmEntry
from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm import catalog
from shared.llm.failover import PROVIDERS, EntryStatus, make_entry
from ui.widgets.settings_group import hint_label
from workers.llm_status import entry_status_text, provider_name

#: Placeholder of the key field per provider.
_KEY_PLACEHOLDERS = {
    "gemini": K.settings.llm_key_ph_gemini,
    "openai": K.settings.llm_key_ph_openai,
    "claude": K.settings.llm_key_ph_claude,
}
_COLUMNS = (K.settings.llm_col_nr, K.settings.llm_col_provider, K.settings.llm_col_label,
            K.settings.llm_col_key, K.settings.llm_col_model, K.settings.llm_col_status)


def masked(api_key: str) -> str:
    """The start of a key and an ellipsis; the key itself is never shown."""
    return f"{api_key[:8]}…" if api_key else ""


class LlmEntryTable(QWidget):
    """Table of the AI entries with Add / Remove / Up / Down and a row editor.

    Args:
        statuses: Returns what each entry of the running list is doing
            (``FailoverList.statuses``), for the status column.
        parent: Parent widget.
    """

    def __init__(self, statuses: Callable[[], list[EntryStatus]],
                 parent: QWidget | None = None) -> None:
        """Build the widgets; :meth:`load` fills them."""
        super().__init__(parent)
        self._statuses = statuses
        self._rows: list[dict] = []
        self._filling = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.hint_order, self.hint_gemini, self.empty_hint = (hint_label(), hint_label(),
                                                              hint_label())
        for label in (self.hint_order, self.hint_gemini):
            layout.addWidget(label)
        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setMinimumHeight(140)
        self.table.currentCellChanged.connect(lambda row, *_: self._show_row(row))
        layout.addWidget(self.table)
        layout.addWidget(self.empty_hint)
        layout.addLayout(self._build_editor())
        layout.addLayout(self._build_buttons())
        self.retranslate()

    def _build_editor(self) -> QHBoxLayout:
        """The row editor: provider, key (password echo), model, label."""
        row = QHBoxLayout()
        self.provider_combo = QComboBox()
        for provider in PROVIDERS:
            self.provider_combo.addItem(provider, provider)
        self.key_input = QLineEdit()
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self.label_input = QLineEdit()
        self.provider_combo.currentIndexChanged.connect(self._provider_changed)
        self.key_input.textEdited.connect(lambda text: self._edit("api_key", text.strip()))
        self.model_combo.currentTextChanged.connect(lambda text: self._edit("model", text.strip()))
        self.label_input.textEdited.connect(lambda text: self._edit("label", text.strip()))
        row.addWidget(self.provider_combo)
        row.addWidget(self.key_input, 2)
        row.addWidget(self.model_combo, 2)
        row.addWidget(self.label_input, 1)
        return row

    def _build_buttons(self) -> QHBoxLayout:
        """Add / Remove / Up / Down."""
        row = QHBoxLayout()
        self.add_btn, self.remove_btn = QPushButton(), QPushButton()
        self.up_btn, self.down_btn = QPushButton(), QPushButton()
        self.add_btn.clicked.connect(self.add_entry)
        self.remove_btn.clicked.connect(self.remove_entry)
        self.up_btn.clicked.connect(lambda: self.move_entry(-1))
        self.down_btn.clicked.connect(lambda: self.move_entry(1))
        for button in (self.add_btn, self.remove_btn, self.up_btn, self.down_btn):
            row.addWidget(button)
        row.addStretch()
        return row

    # ------------------------------------------------------------------ #
    # Data
    # ------------------------------------------------------------------ #

    def load(self, entries: list[LlmEntry]) -> None:
        """Show *entries* (the saved ``llm.entries``) as the working copy."""
        self._rows = [entry.model_dump(include={"id", "provider", "api_key", "model", "label"})
                      for entry in entries]
        self._refresh(0 if self._rows else -1)

    def entries(self) -> list[dict]:
        """The working copy in list order, as ``llm.entries`` takes it."""
        return [dict(row) for row in self._rows]

    def problem(self) -> tuple[int, str] | None:
        """The first row that cannot be saved and why, or None."""
        seen: set[tuple[str, str, str]] = set()
        for index, row in enumerate(self._rows):
            if not row["api_key"]:
                return index, tr(K.settings.llm_need_key)
            if not row["model"]:
                return index, tr(K.settings.llm_need_model)
            identity = (row["provider"], row["api_key"], row["model"])
            if identity in seen:
                return index, tr(K.settings.llm_duplicate)
            seen.add(identity)
        return None

    def select(self, index: int) -> None:
        """Select row *index* (0-based)."""
        self.table.setCurrentCell(index, 0)

    def add_entry(self) -> None:
        """Append a new Gemini entry on the catalog default and select it."""
        self._rows.append({"id": str(uuid.uuid4()), "provider": "gemini", "api_key": "",
                           "model": catalog.default_model("gemini"), "label": ""})
        self._refresh(len(self._rows) - 1)
        self.key_input.setFocus()

    def remove_entry(self, confirm: bool = True) -> None:
        """Remove the selected entry, after a confirmation question."""
        index = self.table.currentRow()
        if not 0 <= index < len(self._rows):
            return
        label = self._rows[index]["label"] or masked(self._rows[index]["api_key"])
        if confirm and QMessageBox.question(
                self, tr(K.settings.llm_remove),
                tr(K.settings.llm_remove_confirm, nr=index + 1, label=label),
        ) != QMessageBox.StandardButton.Yes:
            return
        del self._rows[index]
        self._refresh(min(index, len(self._rows) - 1))

    def move_entry(self, step: int) -> None:
        """Move the selected entry one place up (-1) or down (+1)."""
        index = self.table.currentRow()
        target = index + step
        if not (0 <= index < len(self._rows) and 0 <= target < len(self._rows)):
            return
        self._rows[index], self._rows[target] = self._rows[target], self._rows[index]
        self._refresh(target)

    # ------------------------------------------------------------------ #
    # Display
    # ------------------------------------------------------------------ #

    def _refresh(self, selected: int) -> None:
        """Rebuild the table from the working copy and select *selected*."""
        self._filling = True
        self.table.setRowCount(len(self._rows))
        for index in range(len(self._rows)):
            self._paint_row(index)
        self._filling = False
        self.empty_hint.setVisible(not self._rows)
        self.refresh_status()
        if selected >= 0:
            self.select(selected)
        self._show_row(selected)

    def _paint_row(self, index: int) -> None:
        """Fill the cells of row *index* (status separately)."""
        row = self._rows[index]
        cells = (str(index + 1), provider_name(row["provider"]), row["label"],
                 masked(row["api_key"]), row["model"])
        for column, text in enumerate(cells):
            self.table.setItem(index, column, QTableWidgetItem(text))

    def refresh_status(self) -> None:
        """Show what each saved entry is doing; "" for an unsaved one."""
        now = time.time()
        by_id = {status.entry.id: status for status in self._statuses()}
        for index, row in enumerate(self._rows):
            entry_id = make_entry(1, row["provider"], row["api_key"], row["model"], "").id
            status = by_id.get(entry_id)
            text = entry_status_text(status, now) if status else ""
            self.table.setItem(index, len(_COLUMNS) - 1, QTableWidgetItem(text))

    def _show_row(self, index: int) -> None:
        """Put row *index* into the editor; nothing selected disables it."""
        valid = 0 <= index < len(self._rows)
        for widget in (self.provider_combo, self.key_input, self.model_combo,
                       self.label_input, self.remove_btn, self.up_btn, self.down_btn):
            widget.setEnabled(valid)
        if not valid:
            return
        row = self._rows[index]
        self._filling = True
        self.provider_combo.setCurrentIndex(PROVIDERS.index(row["provider"])
                                            if row["provider"] in PROVIDERS else 0)
        self._fill_models(row["provider"], row["model"])
        self.key_input.setText(row["api_key"])
        self.key_input.setPlaceholderText(tr(_KEY_PLACEHOLDERS.get(row["provider"],
                                                                   K.settings.llm_key_ph_gemini)))
        self.label_input.setText(row["label"])
        self._filling = False

    def _fill_models(self, provider: str, model: str) -> None:
        """The catalog models of *provider* in the model combo, *model* chosen."""
        self.model_combo.clear()
        self.model_combo.addItems([item.id for item in catalog.models(provider)])
        self.model_combo.setCurrentText(model)

    def _provider_changed(self, _index: int) -> None:
        """A new provider: its default model and key placeholder."""
        if self._filling:
            return
        provider = self.provider_combo.currentData()
        self._edit("provider", provider)
        self._filling = True
        self._fill_models(provider, catalog.default_model(provider))
        self._filling = False
        self._edit("model", catalog.default_model(provider))
        self.key_input.setPlaceholderText(tr(_KEY_PLACEHOLDERS[provider]))

    def _edit(self, field: str, value: str) -> None:
        """Write an editor change into the selected row."""
        index = self.table.currentRow()
        if self._filling or not 0 <= index < len(self._rows):
            return
        self._rows[index][field] = value
        self._filling = True
        self._paint_row(index)
        self._filling = False

    def retranslate(self) -> None:
        """The hints and the empty-list text in the active language."""
        self.hint_order.setText(tr(K.settings.llm_hint_order))
        self.hint_gemini.setText(tr(K.settings.llm_hint_gemini_only))
        self.empty_hint.setText(tr(K.common.ai_no_entries))
        self.table.setHorizontalHeaderLabels([tr(key) for key in _COLUMNS])
        for index, provider in enumerate(PROVIDERS):
            self.provider_combo.setItemText(index, provider_name(provider))
        self.label_input.setPlaceholderText(tr(K.settings.llm_label_ph))
        self.model_combo.setToolTip(tr(K.settings.llm_model_tip))
        self.add_btn.setText(tr(K.settings.llm_add))
        self.remove_btn.setText(tr(K.settings.llm_remove))
        self.up_btn.setText(tr(K.settings.llm_up))
        self.down_btn.setText(tr(K.settings.llm_down))
