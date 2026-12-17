#!/usr/bin/env python3
"""
SignatureEditorDialog — per-profile HTML email signature editor.

Layout
------
┌─────────────────────────────────────────────────────────────────────┐
│  Profile: <name>                                                     │
├──────────────────────────────┬──────────────────────────────────────│
│  Variables toolbar           │                                       │
├──────────────────────────────┤                                       │
│                              │                                       │
│   HTML Source  (editor)      │   Preview  (QTextBrowser)            │
│                              │                                       │
│                              │                                       │
├──────────────────────────────┴──────────────────────────────────────│
│  Images:  [thumbnail] sig_img_1  [Insert] [Delete]                  │
│           [thumbnail] sig_img_2  [Insert] [Delete]                  │
│           [ + Add Image ]                                           │
├─────────────────────────────────────────────────────────────────────│
│  hint text                                                           │
├─────────────────────────────────────────────────────────────────────│
│                                         [ Cancel ]  [ 💾 Save ]     │
└─────────────────────────────────────────────────────────────────────┘

Images are stored as  sig_image_1.<ext>, sig_image_2.<ext>, …
inside the profile directory and are editable on disk after install.
CID references:  cid:sig_img_1,  cid:sig_img_2, …
"""

import logging
from pathlib import Path
from typing import Dict, List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFont, QPixmap
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from shared.i18n import get_i18n
from shared.i18n_keys import K

logger = logging.getLogger(__name__)

_THUMB_SIZE = 48  # px, thumbnail square in the image list


class SignatureEditorDialog(QDialog):
    """Modal dialog for editing the HTML email signature.

    Args:
        profile_name: The profile being edited.
        profile_manager: ProfileManager instance.
        profile_data: Current profile data dict (used for live preview).
        parent: Optional parent widget.
    """

    saved = pyqtSignal(str)  # emitted with final HTML on successful save

    def __init__(
        self,
        profile_name: str,
        profile_manager,
        profile_data: dict,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.profile_name = profile_name
        self.profile_manager = profile_manager
        self.profile_data = profile_data
        self.i18n = get_i18n()

        # Lazy-import to avoid circular imports at module level
        from shared.signature_builder import SignatureBuilder
        self._builder = SignatureBuilder(profile_name)

        self._build_ui()
        self._load_existing()
        self._refresh_image_list()
        self._update_preview()

    # =========================================================================
    # UI CONSTRUCTION
    # =========================================================================

    def _build_ui(self) -> None:
        i18n = self.i18n
        self.setWindowTitle(i18n.t(K.signature.editor_title))
        self.setMinimumSize(960, 680)
        self.resize(1100, 740)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # ── Profile label ──────────────────────────────────────────────────
        root.addWidget(QLabel(
            f"<b>{i18n.t(K.signature.profile_label)}:</b> "
            f"{self.profile_name}"
        ))

        # ── Variable insertion toolbar ─────────────────────────────────────
        var_group = QGroupBox(
            i18n.t(K.signature.insert_variables)
        )
        var_layout = QHBoxLayout(var_group)
        var_layout.setSpacing(4)

        for placeholder, key in [
            ("{sender_name}",    K.signature.var_name),
            ("{sender_email}",   K.signature.var_email),
            ("{sender_phone}",   K.signature.var_phone),
            ("{sender_company}", K.signature.var_company),
            ("{sender_website}", K.signature.var_website),
        ]:
            label = i18n.t(key)
            btn = QPushButton(f"{{{label}}}")
            btn.setToolTip(f"Insert {placeholder}")
            btn.setFixedHeight(28)
            btn.clicked.connect(lambda _checked, p=placeholder: self._insert_text(p))
            var_layout.addWidget(btn)
        var_layout.addStretch()
        root.addWidget(var_group)

        # ── Editor / Preview splitter ──────────────────────────────────────
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left: HTML source editor
        ed_widget = QWidget()
        ed_layout = QVBoxLayout(ed_widget)
        ed_layout.setContentsMargins(0, 0, 0, 0)
        ed_layout.addWidget(QLabel(
            f"<b>{i18n.t(K.signature.html_source)}</b>"
        ))
        self.editor = QPlainTextEdit()
        font = QFont("Courier New", 11)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.editor.setFont(font)
        self.editor.setPlaceholderText(
            i18n.t(K.signature.placeholder_hint)
        )
        self.editor.textChanged.connect(self._update_preview)
        ed_layout.addWidget(self.editor)
        splitter.addWidget(ed_widget)

        # Right: preview
        prev_widget = QWidget()
        prev_layout = QVBoxLayout(prev_widget)
        prev_layout.setContentsMargins(0, 0, 0, 0)
        prev_layout.addWidget(QLabel(
            f"<b>{i18n.t(K.signature.preview)}</b>"
        ))
        self.preview = QTextBrowser()
        self.preview.setOpenExternalLinks(False)
        prev_layout.addWidget(self.preview)
        splitter.addWidget(prev_widget)

        splitter.setSizes([560, 420])
        root.addWidget(splitter, stretch=1)

        # ── Image Manager ──────────────────────────────────────────────────
        img_group = QGroupBox(
            i18n.t(K.signature.images_title)
        )
        img_outer = QVBoxLayout(img_group)
        img_outer.setContentsMargins(6, 6, 6, 6)
        img_outer.setSpacing(4)

        # Scrollable list of current images
        self._img_scroll = QScrollArea()
        self._img_scroll.setWidgetResizable(True)
        self._img_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._img_scroll.setFixedHeight(100)
        self._img_list_widget = QWidget()
        self._img_list_layout = QHBoxLayout(self._img_list_widget)
        self._img_list_layout.setContentsMargins(0, 0, 0, 0)
        self._img_list_layout.setSpacing(8)
        self._img_list_layout.addStretch()
        self._img_scroll.setWidget(self._img_list_widget)
        img_outer.addWidget(self._img_scroll)

        # Add image button
        add_row = QHBoxLayout()
        self.add_img_btn = QPushButton(
            f"➕ {i18n.t(K.signature.add_image)}"
        )
        self.add_img_btn.clicked.connect(self._add_image)
        self.add_img_btn.setStyleSheet(
            "background-color: #5C6BC0; color: white; "
            "font-weight: bold; padding: 6px 16px; border-radius: 4px;"
        )
        add_row.addWidget(self.add_img_btn)
        add_row.addStretch()

        img_hint = QLabel(
            i18n.t(K.signature.images_hint)
        )
        img_hint.setWordWrap(True)
        img_hint.setStyleSheet("color: #888; font-size: 11px;")
        add_row.addWidget(img_hint, 1)
        img_outer.addLayout(add_row)

        root.addWidget(img_group)

        # ── Bottom hint ────────────────────────────────────────────────────
        hint = QLabel(
            i18n.t(K.signature.hint)
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #888; font-size: 11px;")
        root.addWidget(hint)

        # ── Dialog buttons ─────────────────────────────────────────────────
        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        save_btn = btn_box.button(QDialogButtonBox.StandardButton.Save)
        save_btn.setText(f"💾 {i18n.t(K.common.save)}")
        save_btn.setStyleSheet(
            "background-color: #4CAF50; color: white; font-weight: bold; "
            "padding: 6px 18px; border-radius: 4px;"
        )
        btn_box.accepted.connect(self._on_save)
        btn_box.rejected.connect(self.reject)
        root.addWidget(btn_box)

    # =========================================================================
    # IMAGE LIST
    # =========================================================================

    def _refresh_image_list(self) -> None:
        """Rebuild the horizontal image strip from disk."""
        # Clear existing widgets (except the trailing stretch)
        while self._img_list_layout.count() > 1:
            item = self._img_list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        images: List[Dict] = self._builder.list_images()

        for info in images:
            card = self._make_image_card(info)
            self._img_list_layout.insertWidget(
                self._img_list_layout.count() - 1, card
            )

        # Show placeholder text when empty
        if not images:
            lbl = QLabel(
                self.i18n.t(K.signature.no_images_yet)
            )
            lbl.setStyleSheet("color: #888; font-size: 11px; padding: 8px;")
            self._img_list_layout.insertWidget(0, lbl)

    def _make_image_card(self, info: Dict) -> QWidget:
        """Build a small card widget for one image entry."""
        i18n = self.i18n
        card = QFrame()
        card.setFrameShape(QFrame.Shape.StyledPanel)
        card.setStyleSheet(
            "QFrame { border: 1px solid #444; border-radius: 4px; "
            "background: #2a2a2a; padding: 4px; }"
        )
        card.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(3)

        # Thumbnail
        thumb = QLabel()
        thumb.setFixedSize(_THUMB_SIZE, _THUMB_SIZE)
        thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        px = QPixmap(str(info["path"]))
        if px.isNull():
            thumb.setText("🖼")
        else:
            thumb.setPixmap(
                px.scaled(_THUMB_SIZE, _THUMB_SIZE,
                           Qt.AspectRatioMode.KeepAspectRatio,
                           Qt.TransformationMode.SmoothTransformation)
            )
        layout.addWidget(thumb, alignment=Qt.AlignmentFlag.AlignCenter)

        # CID label
        cid_lbl = QLabel(f"<b>{info['src']}</b>")
        cid_lbl.setStyleSheet("font-size: 10px; color: #ccc;")
        cid_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(cid_lbl)

        # Filename label
        name_lbl = QLabel(info["name"])
        name_lbl.setStyleSheet("font-size: 9px; color: #888;")
        name_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(name_lbl)

        # Action buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(3)

        insert_btn = QPushButton(i18n.t(K.signature.insert_img_btn))
        insert_btn.setFixedHeight(22)
        insert_btn.setStyleSheet(
            "font-size: 10px; padding: 2px 6px; "
            "background: #3a7bd5; color: white; border-radius: 3px;"
        )
        insert_btn.clicked.connect(
            lambda _c, src=info["src"]: self._insert_image_tag(src)
        )
        btn_row.addWidget(insert_btn)

        del_btn = QPushButton(i18n.t(K.signature.delete_img_btn))
        del_btn.setFixedHeight(22)
        del_btn.setStyleSheet(
            "font-size: 10px; padding: 2px 6px; "
            "background: #c0392b; color: white; border-radius: 3px;"
        )
        del_btn.clicked.connect(
            lambda _c, idx=info["index"]: self._delete_image(idx)
        )
        btn_row.addWidget(del_btn)

        layout.addLayout(btn_row)
        return card

    # =========================================================================
    # IMAGE ACTIONS
    # =========================================================================

    def _add_image(self) -> None:
        """File dialog → save image → refresh list."""
        i18n = self.i18n
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            i18n.t(K.signature.select_image),
            "",
            "Images (*.png *.jpg *.jpeg *.gif *.webp);;All Files (*)",
        )
        if not file_path:
            return
        try:
            info = self._builder.save_image(file_path)
            self._refresh_image_list()
            self._update_preview()
            # Auto-insert tag at cursor
            reply = QMessageBox.question(
                self,
                i18n.t(K.signature.image_added_title),
                i18n.t(K.signature.image_added_insert).format(name=info["name"]),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._insert_image_tag(info["src"])
        except Exception as exc:
            logger.error(f"Failed to add signature image: {exc}")
            QMessageBox.critical(
                self,
                i18n.t(K.common.error),
                f"{i18n.t(K.signature.image_add_error)}:\n\n{exc}",
            )

    def _delete_image(self, index: int) -> None:
        """Confirm and delete image at *index*."""
        i18n = self.i18n
        reply = QMessageBox.question(
            self,
            i18n.t(K.signature.delete_img_title),
            i18n.t(K.signature.delete_img_confirm).format(index=index),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._builder.delete_image(index)
        self._refresh_image_list()
        self._update_preview()

    def _insert_image_tag(self, src: str) -> None:
        """Insert an <img> tag with *src* at the editor cursor."""
        self._insert_text(
            f'<img src="{src}" alt="" style="max-width:150px;height:auto;">'
        )

    # =========================================================================
    # LOAD / SAVE
    # =========================================================================

    def _load_existing(self) -> None:
        """Load the existing signature.html (if any) into the editor."""
        html = self.profile_manager.get_signature(self.profile_name)
        if html:
            self.editor.setPlainText(html)

    def _on_save(self) -> None:
        html = self.editor.toPlainText().strip()
        try:
            self.profile_manager.save_signature(self.profile_name, html)
            self.saved.emit(html)
            logger.info(f"Signature saved for profile '{self.profile_name}'")
            self.accept()
        except Exception as exc:
            logger.error(f"Failed to save signature: {exc}")
            QMessageBox.critical(
                self,
                self.i18n.t(K.common.error),
                f"{self.i18n.t(K.signature.save_error)}:\n\n{exc}",
            )

    # =========================================================================
    # EDITOR HELPERS
    # =========================================================================

    def _insert_text(self, text: str) -> None:
        cursor = self.editor.textCursor()
        cursor.insertText(text)
        self.editor.setTextCursor(cursor)
        self.editor.setFocus()

    def _update_preview(self) -> None:
        """Re-render preview with real profile values and local image paths."""
        html = self.editor.toPlainText()
        if not html.strip():
            self.preview.setHtml(
                f'<i style="color:#888;">'
                f'{self.i18n.t(K.signature.empty_preview)}'
                f"</i>"
            )
            return

        rendered = self._builder._render(html, self.profile_data)

        # Replace cid: references with local file:// paths for QTextBrowser preview
        for info in self._builder.list_images():
            local_uri = Path(str(info["path"])).as_uri()
            rendered = rendered.replace(info["src"], local_uri)

        self.preview.setHtml(
            "<html><body style='font-family:Arial,sans-serif;font-size:13px;'>"
            f"{rendered}"
            "</body></html>"
        )
