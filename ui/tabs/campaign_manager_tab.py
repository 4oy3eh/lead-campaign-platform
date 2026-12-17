#!/usr/bin/env python3
"""
CampaignManagerTab — live overview of all running campaigns across all profiles.

Each active campaign is shown as a card with:
  - Profile name + campaign type
  - Progress bar (current / total)
  - Sent / Failed / Skipped counters
  - Status text from the worker
  - Countdown to next send (MM:SS)
  - Rate-limit indicator (MM:SS remaining)
  - Pause/Resume and Stop buttons

A single 1-second QTimer drives all countdown updates. No per-card timers.

Signals emitted to MainWindow:
  pause_requested(profile_id: str)  — toggle pause on the identified campaign
  stop_requested(profile_id: str)   — stop the identified campaign
"""

from __future__ import annotations

from datetime import datetime
from typing import Dict

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from controllers.campaign_registry import CampaignRegistry, CampaignSession
from shared.i18n import get_i18n
from shared.i18n_keys import K
from ui.theme import ThemeManager


class CampaignCard(QFrame):
    """Visual card representing one active campaign.

    Attributes:
        profile_id: The UUID of the profile this card represents.
        pause_clicked: Emitted when the Pause/Resume button is clicked.
        stop_clicked: Emitted when the Stop button is clicked.
    """

    pause_clicked = pyqtSignal()
    stop_clicked = pyqtSignal()

    def __init__(self, profile_id: str, profile_name: str, campaign_type: str) -> None:
        super().__init__()
        self.profile_id = profile_id
        self._init_ui(profile_name, campaign_type)

    def _init_ui(self, profile_name: str, campaign_type: str) -> None:
        """Build the card layout."""
        self.setFrameShape(QFrame.Shape.Box)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout()
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)
        self.setLayout(layout)

        # ── Header row ────────────────────────────────────────────────────────
        header = QHBoxLayout()
        self.profile_label = QLabel(f"{profile_name}  —  {campaign_type}")
        self.profile_label.setStyleSheet("font-weight: bold; font-size: 14px;")
        header.addWidget(self.profile_label)
        header.addStretch()
        self.started_label = QLabel()
        self.started_label.setStyleSheet("font-size: 11px;")
        header.addWidget(self.started_label)
        layout.addLayout(header)

        # ── Progress bar ──────────────────────────────────────────────────────
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFormat("%v / %m")
        layout.addWidget(self.progress_bar)

        # ── Counters row ──────────────────────────────────────────────────────
        counters = QHBoxLayout()
        i18n = get_i18n()
        self.sent_label = QLabel(f"✅ {i18n.t(K.status.sent)}: 0")
        self.failed_label = QLabel(f"❌ {i18n.t(K.status.failed)}: 0")
        self.skipped_label = QLabel(f"⏭ {i18n.t(K.forms.skipped_label)}: 0")
        counters.addWidget(self.sent_label)
        counters.addWidget(self.failed_label)
        counters.addWidget(self.skipped_label)
        counters.addStretch()
        layout.addLayout(counters)

        # ── Status + timers ───────────────────────────────────────────────────
        self.status_label = QLabel()
        self.status_label.setStyleSheet("font-size: 12px;")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.countdown_label = QLabel()
        self.countdown_label.setStyleSheet("font-size: 12px;")
        self.countdown_label.setVisible(False)
        layout.addWidget(self.countdown_label)

        self.rate_limit_label = QLabel()
        self.rate_limit_label.setStyleSheet("font-weight: bold; font-size: 12px;")
        self.rate_limit_label.setVisible(False)
        layout.addWidget(self.rate_limit_label)

        # ── Control buttons ───────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        self.pause_btn = QPushButton(i18n.t(K.campaign_manager.pause))
        self.pause_btn.setFixedWidth(90)
        self.stop_btn = QPushButton(i18n.t(K.campaign_manager.stop))
        self.stop_btn.setFixedWidth(90)
        self.pause_btn.clicked.connect(self.pause_clicked)
        self.stop_btn.clicked.connect(self.stop_clicked)
        btn_row.addWidget(self.pause_btn)
        btn_row.addWidget(self.stop_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        # Apply theme only after every styled widget exists — _apply_card_theme
        # references sent_label/failed_label/stop_btn/etc.
        self._apply_card_theme(ThemeManager.instance().current_theme)
        ThemeManager.instance().theme_changed.connect(self._apply_card_theme)

    # ── Theme ─────────────────────────────────────────────────────────────────

    def _apply_card_theme(self, _theme_name: str) -> None:
        c = ThemeManager.instance().colors
        self.setStyleSheet(
            f"QFrame {{ background: {c['bg_secondary']}; border: 1px solid {c['border']};"
            f" border-radius: 6px; margin: 4px; padding: 4px; }}"
        )
        self.sent_label.setStyleSheet(f"color: {c['accent_green']};")
        self.failed_label.setStyleSheet(f"color: {c['accent_red']};")
        self.skipped_label.setStyleSheet(f"color: {c['text_disabled']};")
        self.countdown_label.setStyleSheet(f"color: {c['accent_blue']}; font-size: 12px;")
        self.rate_limit_label.setStyleSheet(
            f"color: {c['accent_yellow']}; font-weight: bold; font-size: 12px;"
        )
        self.stop_btn.setStyleSheet(
            f"QPushButton {{ background: {c['accent_red']}; color: white;"
            f" border-radius: 4px; padding: 4px; }}"
            f"QPushButton:hover {{ background: #EF5350; }}"
        )

    # ── Public update methods ─────────────────────────────────────────────────

    def update_from_session(self, session: CampaignSession) -> None:
        """Refresh all static fields from the current session state.

        Args:
            session: The CampaignSession to display.
        """
        i18n = get_i18n()

        if session.total > 0:
            self.progress_bar.setMaximum(session.total)
            self.progress_bar.setValue(session.current)
        else:
            self.progress_bar.setMaximum(1)
            self.progress_bar.setValue(0)

        self.sent_label.setText(f"✅ {i18n.t(K.status.sent)}: {session.sent}")
        self.failed_label.setText(f"❌ {i18n.t(K.status.failed)}: {session.failed}")
        self.skipped_label.setText(f"⏭ {i18n.t(K.forms.skipped_label)}: {session.skipped}")
        self.status_label.setText(session.status_text)
        self.started_label.setText(
            f"{i18n.t(K.campaign_manager.started_at)}: "
            f"{session.started_at.strftime('%H:%M')}"
        )

        if session.is_paused:
            self.pause_btn.setText(i18n.t(K.campaign_manager.resume))
        else:
            self.pause_btn.setText(i18n.t(K.campaign_manager.pause))

    def update_timers(self, session: CampaignSession, now: datetime) -> None:
        """Update countdown and rate-limit display. Called every second by global timer.

        Args:
            session: Current session state (reads next_send_at, rate_limit_until).
            now: Current datetime for delta calculation.
        """
        i18n = get_i18n()

        if session.rate_limit_until and session.rate_limit_until > now:
            remaining = (session.rate_limit_until - now).total_seconds()
            mins, secs = divmod(int(remaining), 60)
            label = i18n.t(K.campaign_manager.rate_limited)
            self.rate_limit_label.setText(f"⚠️ {label}: {mins:02d}:{secs:02d}")
            self.rate_limit_label.setVisible(True)
            self.countdown_label.setVisible(False)
        elif session.next_send_at and session.next_send_at > now and not session.is_paused:
            remaining = (session.next_send_at - now).total_seconds()
            mins, secs = divmod(int(remaining), 60)
            label = i18n.t(K.campaign_manager.next_send)
            self.countdown_label.setText(f"⏱ {label}: {mins:02d}:{secs:02d}")
            self.countdown_label.setVisible(True)
            self.rate_limit_label.setVisible(False)
        else:
            self.countdown_label.setVisible(False)
            self.rate_limit_label.setVisible(False)

    def retranslate(self) -> None:
        """Update button labels to the current language."""
        i18n = get_i18n()
        self.stop_btn.setText(i18n.t(K.campaign_manager.stop))


class CampaignManagerTab(QWidget):
    """Tab showing all currently running campaigns as live cards.

    Reads exclusively from CampaignRegistry — never imports worker classes.
    Pause/Stop actions are forwarded as signals to MainWindow, which
    interacts with the workers.

    Signals:
        pause_requested(profile_id): Toggle pause for the identified campaign.
        stop_requested(profile_id): Stop the identified campaign.
    """

    pause_requested = pyqtSignal(str)  # profile_id
    stop_requested = pyqtSignal(str)   # profile_id

    def __init__(self, registry: CampaignRegistry) -> None:
        super().__init__()
        self.registry = registry
        self.i18n = get_i18n()
        self._cards: Dict[str, CampaignCard] = {}
        self._queued_frames: list[QFrame] = []
        self._queued_info: list[dict] = []
        self._init_ui()
        self._connect_registry()
        self._start_tick_timer()

    def _init_ui(self) -> None:
        """Build the tab layout: empty-state label + scrollable cards area."""
        layout = QVBoxLayout()
        layout.setContentsMargins(12, 12, 12, 12)
        self.setLayout(layout)

        self.empty_label = QLabel()
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setStyleSheet("color: #888; font-size: 14px; padding: 40px;")
        layout.addWidget(self.empty_label)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        self._cards_container = QWidget()
        self._cards_container.setStyleSheet("background: transparent;")
        self._cards_layout = QVBoxLayout()
        self._cards_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._cards_layout.setSpacing(4)
        self._cards_container.setLayout(self._cards_layout)
        scroll.setWidget(self._cards_container)
        layout.addWidget(scroll)

        # Passive cards for scheduled campaigns waiting behind a busy profile
        # (fed by MainWindow from CampaignLauncher.queue_changed).
        self._queued_layout = QVBoxLayout()
        self._queued_layout.setSpacing(4)
        layout.addLayout(self._queued_layout)

        self._update_empty_state()

    # ── Queued campaigns (passive cards) ──────────────────────────────────────

    def set_queued(self, queued: list[dict]) -> None:
        """Render passive cards for queued scheduled campaigns.

        Args:
            queued: List of dicts with keys ``id``, ``name``, ``profile_name``
                (built by MainWindow from the launcher's queue).
        """
        self._queued_info = list(queued)
        for frame in self._queued_frames:
            self._queued_layout.removeWidget(frame)
            frame.deleteLater()
        self._queued_frames = []

        for c in self._queued_info:
            frame = QFrame()
            frame.setFrameShape(QFrame.Shape.Box)
            frame.setStyleSheet(
                "QFrame { border: 1px dashed #FFB84D; border-radius: 6px;"
                " margin: 4px; padding: 6px; }"
            )
            row = QHBoxLayout(frame)
            row.setContentsMargins(10, 6, 10, 6)
            label = QLabel(
                f"⏳ {self.i18n.t(K.campaign_manager.queued)}: "
                f"#{c.get('id')} «{c.get('name', '')}» — {c.get('profile_name', '')} — "
                f"{self.i18n.t(K.campaign_manager.queued_hint)}"
            )
            label.setStyleSheet("color: #FFB84D; font-size: 12px; border: none;")
            label.setWordWrap(True)
            row.addWidget(label)
            self._queued_layout.addWidget(frame)
            self._queued_frames.append(frame)

        self._update_empty_state()

    def _connect_registry(self) -> None:
        """Subscribe to registry signals."""
        self.registry.session_added.connect(self._on_session_added)
        self.registry.session_removed.connect(self._on_session_removed)
        self.registry.session_updated.connect(self._on_session_updated)

    def _start_tick_timer(self) -> None:
        """Start the 1-second global timer that drives all countdown displays."""
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._tick)
        self._tick_timer.start()

    # ── Registry signal handlers ──────────────────────────────────────────────

    def _on_session_added(self, profile_id: str) -> None:
        """Create a new card for the added campaign session."""
        session = self.registry.get_session(profile_id)
        if session is None:
            return
        type_label = self._type_label(session.campaign_type)
        card = CampaignCard(profile_id, session.profile_name, type_label)
        card.update_from_session(session)
        card.pause_clicked.connect(lambda pid=profile_id: self.pause_requested.emit(pid))
        card.stop_clicked.connect(lambda pid=profile_id: self.stop_requested.emit(pid))
        self._cards[profile_id] = card
        self._cards_layout.addWidget(card)
        self._update_empty_state()

    def _on_session_removed(self, profile_id: str) -> None:
        """Remove and destroy the card for the finished/stopped campaign."""
        card = self._cards.pop(profile_id, None)
        if card:
            self._cards_layout.removeWidget(card)
            card.deleteLater()
        self._update_empty_state()

    def _on_session_updated(self, profile_id: str) -> None:
        """Refresh the card for the updated session."""
        card = self._cards.get(profile_id)
        if card is None:
            return
        session = self.registry.get_session(profile_id)
        if session:
            card.update_from_session(session)

    # ── Tick handler ──────────────────────────────────────────────────────────

    def _tick(self) -> None:
        """Update countdown/rate-limit timers on all visible cards (called every 1s)."""
        now = datetime.now()
        for profile_id, card in self._cards.items():
            session = self.registry.get_session(profile_id)
            if session:
                card.update_timers(session, now)

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _type_label(self, campaign_type: str) -> str:
        """Return a human-readable label for the campaign type.

        Args:
            campaign_type: Internal campaign type string.
        """
        mapping = {
            'email': self.i18n.t(K.campaign_manager.type_email),
            'forms_send': self.i18n.t(K.campaign_manager.type_forms_send),
            'followup': self.i18n.t(K.campaign_manager.type_followup),
        }
        return mapping.get(campaign_type, campaign_type)

    def _update_empty_state(self) -> None:
        """Show/hide the empty-state label based on whether any cards exist."""
        has_cards = bool(self._cards) or bool(self._queued_frames)
        self.empty_label.setVisible(not has_cards)

    def retranslate(self) -> None:
        """Update all translatable text to the current language."""
        self.i18n = get_i18n()
        self.empty_label.setText(
            self.i18n.t(K.campaign_manager.no_active)
        )
        for card in self._cards.values():
            card.retranslate()
