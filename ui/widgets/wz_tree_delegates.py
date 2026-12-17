"""Painting of the WZ tree's count and profile columns.

* :class:`WZCountBarDelegate` draws a bar (relative to the largest sibling)
  behind the number. When counts change it animates from the old to the new
  value (~400 ms) and shows a fading "+1.234" badge for rows that grew.
* :class:`WZProfileDotsDelegate` draws one dot per profile covering a row, in
  a colour stable per profile UUID, after a status marker: red outline = has
  companies but no profile, green = one profile, amber = several.
"""
from __future__ import annotations

import zlib
from collections.abc import Callable

from PyQt6.QtCore import QEasingCurve, QModelIndex, QRectF, Qt, QVariantAnimation
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem, QWidget

from ui.theme import ThemeManager
from ui.widgets.wz_tree_model import CodeRole, CountRole, CoverageRole, SiblingMaxRole

#: Bar transition length (ms).
BAR_MS = 400
#: Lifetime of a delta badge (ms).
BADGE_MS = 2500


def profile_color(profile_id: str) -> QColor:
    """A colour stable per profile UUID (independent of hash seeds)."""
    hue = zlib.crc32(profile_id.encode("utf-8")) % 360
    return QColor.fromHsv(hue, 160, 220)


def _theme(name: str, fallback: str) -> QColor:
    """A theme colour by name."""
    try:
        return QColor(ThemeManager.instance().colors.get(name, fallback))
    except Exception:  # noqa: BLE001 - theme not initialised (tests)
        return QColor(fallback)


class WZCountBarDelegate(QStyledItemDelegate):
    """Count with a sibling-relative bar, animated on change.

    Args:
        repaint: Called on every animation frame (the view's viewport update).
        parent: Owner.
    """

    def __init__(self, repaint: Callable[[], None], parent=None) -> None:
        super().__init__(parent)
        self._repaint = repaint
        self._old: dict[str, int] = {}
        self._elapsed = 1.0  # fraction of BADGE_MS since the last change
        self._animation = QVariantAnimation(self)
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(1.0)
        self._animation.setDuration(BADGE_MS)
        self._animation.setEasingCurve(QEasingCurve.Type.Linear)
        self._animation.valueChanged.connect(self._on_frame)

    def start_transition(self, old_counts: dict[str, int]) -> None:
        """Animate from *old_counts* (code → count) to the model's new values."""
        self._old = dict(old_counts)
        self._animation.stop()
        self._elapsed = 0.0
        self._animation.start()

    def is_animating(self) -> bool:
        """Whether a transition is running."""
        return self._animation.state() == QVariantAnimation.State.Running

    def _on_frame(self, value: float) -> None:
        """Advance the transition and repaint."""
        self._elapsed = float(value)
        if self._elapsed >= 1.0:
            self._old = {}
        self._repaint()

    def _shown_value(self, code: str, value: int) -> float:
        """The value to draw at this moment of the transition."""
        old = self._old.get(code)
        if old is None:
            return float(value)
        progress = QEasingCurve(QEasingCurve.Type.OutCubic).valueForProgress(
            min(1.0, self._elapsed * BADGE_MS / BAR_MS))
        return old + (value - old) * progress

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        """Bar, number and (while fading) the delta badge."""
        code = index.data(CodeRole) or ""
        value = int(index.data(CountRole) or 0)
        top = max(1, int(index.data(SiblingMaxRole) or 0))
        shown = self._shown_value(code, value)
        self._paint_background(painter, option)
        rect = QRectF(option.rect).adjusted(4, 4, -4, -4)
        bar = QRectF(rect.left(), rect.top(), rect.width() * min(1.0, shown / top), rect.height())
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = _theme("accent_blue", "#2196F3")
        color.setAlpha(70)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(bar, 3, 3)
        painter.setPen(option.palette.color(option.palette.ColorRole.Text))
        text = f"{int(round(shown)):,}".replace(",", ".")
        painter.drawText(rect, int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), text)
        self._paint_badge(painter, rect, code, value)
        painter.restore()

    def _paint_background(self, painter: QPainter, option: QStyleOptionViewItem) -> None:
        """Selection / hover background as the style draws it."""
        opt = QStyleOptionViewItem(option)
        opt.text = ""
        widget: QWidget | None = option.widget
        style = widget.style() if widget is not None else None
        if style is not None:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)

    def _paint_badge(self, painter: QPainter, rect: QRectF, code: str, value: int) -> None:
        """A fading "+n" next to the bar for rows that grew."""
        old = self._old.get(code)
        if old is None or value <= old or self._elapsed >= 1.0:
            return
        color = _theme("accent_green", "#4CAF50")
        color.setAlphaF(max(0.0, 1.0 - self._elapsed))
        painter.setPen(color)
        badge = f"+{value - old:,}".replace(",", ".")
        painter.drawText(rect.adjusted(2, 0, 0, 0),
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), badge)


class WZProfileDotsDelegate(QStyledItemDelegate):
    """Status marker plus one coloured dot per covering profile."""

    DOT = 9

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        """Draw the marker and the dots."""
        opt = QStyleOptionViewItem(option)
        opt.text = ""
        widget = option.widget
        if widget is not None:
            widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)
        profiles = sorted(index.data(CoverageRole) or ())
        count = int(index.data(CountRole) or 0)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        y = option.rect.center().y() - self.DOT / 2
        x = option.rect.left() + 6
        marker = self._marker(len(profiles), count)
        if marker is not None:
            painter.setPen(QPen(marker, 2))
            painter.setBrush(Qt.BrushStyle.NoBrush if not profiles else marker)
            painter.drawEllipse(QRectF(x, y, self.DOT, self.DOT))
            x += self.DOT + 6
        painter.setPen(Qt.PenStyle.NoPen)
        for profile_id in profiles:
            if x + self.DOT > option.rect.right():
                break
            painter.setBrush(profile_color(profile_id))
            painter.drawEllipse(QRectF(x, y, self.DOT, self.DOT))
            x += self.DOT + 3
        painter.restore()

    @staticmethod
    def _marker(profiles: int, companies: int) -> QColor | None:
        """Status colour: red outline, green, amber, or none."""
        if profiles == 0:
            return _theme("accent_red", "#F44336") if companies > 0 else None
        if profiles == 1:
            return _theme("accent_green", "#4CAF50")
        return _theme("accent_yellow", "#FFC107")
