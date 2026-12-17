#!/usr/bin/env python3
"""
PDF Preview Dialog

Shows rendered pages of a PDF file in a small non-modal window.
Supports live updates via update_pdf() — used by the PDF Margins
section to show real-time margin changes.

Requires pymupdf for page rendering.
"""

from typing import Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from shared.i18n import get_i18n
from shared.i18n_keys import K
from ui.theme import ThemeManager

# Base render width in pixels at zoom=1.0 (≈ A4 at screen resolution)
_BASE_WIDTH_PX: int = 340
_ZOOM_STEP: float = 0.15
_ZOOM_MIN: float = 0.4
_ZOOM_MAX: float = 3.0


class PDFPreviewDialog(QDialog):
    """Non-modal dialog that displays PDF pages as scaled images.

    Pages are rendered once at full resolution into _source_pixmaps and then
    scaled on screen according to _zoom.  This means zoom changes never touch
    the file system — the temporary PDF has already been deleted by the time
    the user clicks + or −.

    Zoom is controlled via +/− buttons or the mouse wheel anywhere on the
    dialog (the scroll-area's wheelEvent is also overridden so it doesn't
    consume the event before the dialog sees it).

    When more than one document variant is available (e.g. letter 1 vs.
    letter 2), a toggle button next to the zoom controls cycles between them.
    The dialog itself does not render the variants — it only tracks the
    selection and emits ``variant_changed``; the owner regenerates the PDF and
    calls :meth:`update_pdf`.
    """

    #: Emitted with the new variant index after the user clicks the toggle.
    variant_changed = pyqtSignal(int)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(get_i18n().t(K.company.pdf_preview_title))
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowMinimizeButtonHint,
        )
        self.resize(760, 560)
        self.setMinimumSize(400, 300)

        self._zoom: float = 1.0
        # Full-resolution pixmaps (rendered at _BASE_WIDTH_PX).
        # Stored so zoom can rescale without re-reading the file.
        self._source_pixmaps: list[QPixmap] = []

        # Document variants (e.g. ["Letter 1", "Letter 2"]). Empty -> single
        # document, toggle button hidden.
        self._variant_labels: list[str] = []
        self._current_variant: int = 0

        self._build_ui()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # Status label shown during regeneration
        self._status_label = QLabel("")
        self._status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status_label.setStyleSheet(
            f"color: {ThemeManager.instance().color('text_placeholder')}; font-size: 11px;"
        )
        self._status_label.setVisible(False)
        root.addWidget(self._status_label)

        # Scroll area holding page images
        self._scroll = _WheelPassthroughScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self._pages_widget = QWidget()
        self._pages_layout = QHBoxLayout(self._pages_widget)
        self._pages_layout.setContentsMargins(8, 8, 8, 8)
        self._pages_layout.setSpacing(12)
        self._pages_layout.addStretch()
        self._scroll.setWidget(self._pages_widget)
        root.addWidget(self._scroll, 1)

        # Bottom bar: variant toggle + zoom controls + close button
        btn_row = QHBoxLayout()

        # Document variant toggle (hidden until set_variants() is called with
        # two or more labels). Sits next to the zoom controls as requested.
        self._variant_btn = QPushButton()
        self._variant_btn.setFixedHeight(28)
        self._variant_btn.setStyleSheet(
            "background-color: #555; color: white; font-size: 12px; "
            "padding: 4px 12px; border-radius: 4px;"
        )
        self._variant_btn.setToolTip(
            get_i18n().t(K.company.pdf_preview_variant_tip)
        )
        self._variant_btn.clicked.connect(self._cycle_variant)
        self._variant_btn.setVisible(False)
        btn_row.addWidget(self._variant_btn)
        btn_row.addSpacing(12)

        self._zoom_out_btn = QPushButton("−")
        self._zoom_out_btn.setFixedSize(30, 28)
        self._zoom_out_btn.setStyleSheet(
            "background-color: #555; color: white; font-size: 16px; border-radius: 4px;"
        )
        self._zoom_out_btn.setToolTip(
            get_i18n().t(K.company.pdf_zoom_out_tip)
        )
        self._zoom_out_btn.clicked.connect(self._zoom_out)

        self._zoom_label = QLabel("100%")
        self._zoom_label.setFixedWidth(46)
        self._zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._zoom_label.setStyleSheet(
            f"color: {ThemeManager.instance().color('text_secondary')}; font-size: 12px;"
        )

        self._zoom_in_btn = QPushButton("+")
        self._zoom_in_btn.setFixedSize(30, 28)
        self._zoom_in_btn.setStyleSheet(
            "background-color: #555; color: white; font-size: 16px; border-radius: 4px;"
        )
        self._zoom_in_btn.setToolTip(
            get_i18n().t(K.company.pdf_zoom_in_tip)
        )
        self._zoom_in_btn.clicked.connect(self._zoom_in)

        btn_row.addWidget(self._zoom_out_btn)
        btn_row.addWidget(self._zoom_label)
        btn_row.addWidget(self._zoom_in_btn)
        btn_row.addStretch()

        close_btn = QPushButton(get_i18n().t(K.common.close))
        close_btn.setStyleSheet(
            "background-color: #555; color: white; padding: 5px 18px; border-radius: 4px;"
        )
        close_btn.clicked.connect(self.close)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

        self._update_zoom_buttons()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def update_pdf(self, pdf_path: str) -> None:
        """Replace displayed pages with those from *pdf_path*.

        Renders the PDF into full-resolution pixmaps that are kept in memory,
        then scales them to the current zoom level.  The file is only read
        here — zoom changes afterwards do not access the filesystem.

        Args:
            pdf_path: Absolute path to the PDF file to render.
        """
        self._set_status(
            get_i18n().t(K.company.pdf_updating), visible=True
        )
        try:
            self._source_pixmaps = self._render_pages(pdf_path)
            self._apply_zoom()
        except Exception as exc:
            self._set_status(
                get_i18n().t(K.company.pdf_render_error, error=exc),
                visible=True,
            )
            return
        finally:
            self._set_status("", visible=False)

    # ------------------------------------------------------------------
    # Document variants
    # ------------------------------------------------------------------

    def set_variants(self, labels: list[str], current: int = 0) -> None:
        """Configure the document-variant toggle button.

        The toggle is only shown when two or more labels are given.  The dialog
        does not render the variants itself; it tracks the selection and emits
        :attr:`variant_changed` so the owner can regenerate the PDF.

        Args:
            labels: Display names, one per variant (e.g. ["Letter 1", "Letter 2"]).
            current: Index of the initially selected variant.
        """
        self._variant_labels = list(labels)
        if self._variant_labels:
            self._current_variant = max(0, min(current, len(self._variant_labels) - 1))
        else:
            self._current_variant = 0
        self._update_variant_button()

    @property
    def current_variant(self) -> int:
        """Index of the variant currently selected in the toggle button."""
        return self._current_variant

    def _cycle_variant(self) -> None:
        if len(self._variant_labels) < 2:
            return
        self._current_variant = (self._current_variant + 1) % len(self._variant_labels)
        self._update_variant_button()
        self.variant_changed.emit(self._current_variant)

    def _update_variant_button(self) -> None:
        if len(self._variant_labels) >= 2:
            self._variant_btn.setText(f"📄 {self._variant_labels[self._current_variant]}")
            self._variant_btn.setVisible(True)
        else:
            self._variant_btn.setVisible(False)

    # ------------------------------------------------------------------
    # Zoom
    # ------------------------------------------------------------------

    def _zoom_in(self) -> None:
        self._set_zoom(self._zoom + _ZOOM_STEP)

    def _zoom_out(self) -> None:
        self._set_zoom(self._zoom - _ZOOM_STEP)

    def _set_zoom(self, value: float) -> None:
        clamped = max(_ZOOM_MIN, min(_ZOOM_MAX, round(value, 4)))
        if abs(clamped - self._zoom) < 0.001:
            return
        self._zoom = clamped
        self._zoom_label.setText(f"{round(clamped * 100)}%")
        self._update_zoom_buttons()
        if self._source_pixmaps:
            self._apply_zoom()

    def _update_zoom_buttons(self) -> None:
        self._zoom_out_btn.setEnabled(self._zoom > _ZOOM_MIN + 0.001)
        self._zoom_in_btn.setEnabled(self._zoom < _ZOOM_MAX - 0.001)

    def wheelEvent(self, event) -> None:  # type: ignore[override]
        delta = event.angleDelta().y()
        if delta > 0:
            self._zoom_in()
        elif delta < 0:
            self._zoom_out()
        event.accept()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _render_pages(self, pdf_path: str) -> list[QPixmap]:
        """Render PDF pages to pixmaps at the base resolution (zoom-independent).

        Args:
            pdf_path: Path to the PDF file.

        Returns:
            List of QPixmap at _BASE_WIDTH_PX width, one per page.

        Raises:
            ImportError: If pymupdf is not installed.
            RuntimeError: If the file cannot be opened.
        """
        try:
            import pymupdf
        except ImportError as exc:
            raise ImportError(
                "pymupdf is required for PDF preview. "
                "Install it with: pip install pymupdf"
            ) from exc

        doc = pymupdf.open(pdf_path)
        result: list[QPixmap] = []
        for page in doc:
            # Render at 2× base width so downscaling at low zoom looks sharp
            zoom_factor = (_BASE_WIDTH_PX * 2) / page.rect.width
            mat = pymupdf.Matrix(zoom_factor, zoom_factor)
            pix = page.get_pixmap(matrix=mat, alpha=False)
            img = QImage(
                bytes(pix.samples),   # explicit copy — avoids use-after-free when doc closes
                pix.width,
                pix.height,
                pix.stride,
                QImage.Format.Format_RGB888,
            )
            result.append(QPixmap.fromImage(img))
        doc.close()
        return result

    def _apply_zoom(self) -> None:
        """Scale _source_pixmaps to the current zoom and refresh page labels."""
        target_w = max(40, round(_BASE_WIDTH_PX * self._zoom))
        scaled = [
            p.scaledToWidth(target_w, Qt.TransformationMode.SmoothTransformation)
            for p in self._source_pixmaps
        ]
        self._display_pages(scaled)

    def _display_pages(self, pixmaps: list[QPixmap]) -> None:
        """Replace all page labels with new pixmaps.

        Existing widgets are removed synchronously (via setParent(None))
        before new ones are added, which avoids the deleteLater + processEvents
        race condition.

        Args:
            pixmaps: Scaled QPixmap objects to display.
        """
        # Collect old widgets and detach them from the layout synchronously
        old_widgets: list[QWidget] = []
        while self._pages_layout.count() > 1:
            item = self._pages_layout.takeAt(0)
            w = item.widget() if item else None
            if w is not None:
                w.setParent(None)  # type: ignore[call-overload]
                old_widgets.append(w)

        for pix in pixmaps:
            lbl = QLabel()
            lbl.setPixmap(pix)
            lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            lbl.setStyleSheet("border: 1px solid #444; background: white;")
            self._pages_layout.insertWidget(self._pages_layout.count() - 1, lbl)

        # Delete old widgets after new ones are in place
        for w in old_widgets:
            w.deleteLater()

    def _set_status(self, text: str, *, visible: bool) -> None:
        self._status_label.setText(text)
        self._status_label.setVisible(visible)
        QApplication.processEvents()


class _WheelPassthroughScrollArea(QScrollArea):
    """QScrollArea that forwards wheel events to its parent dialog.

    Without this, the scroll area consumes wheel events and zoom via scroll
    wheel would only work when the mouse is outside the scroll area.
    """

    def wheelEvent(self, event) -> None:  # type: ignore[override]
        # Propagate to parent (PDFPreviewDialog.wheelEvent handles zoom)
        parent = self.parent()
        if parent is not None:
            QApplication.sendEvent(parent, event)
        else:
            super().wheelEvent(event)
