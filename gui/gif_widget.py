"""GIF widget — dark palette, animated inline display.

Renders animated GIFs embedded directly in the chat transcript.
Matches ChartWidget styling and design tokens.
"""

import os
from importlib.util import find_spec

from qgis.PyQt.QtCore import QCoreApplication, Qt
from qgis.PyQt.QtGui import QMovie
from qgis.PyQt.QtWidgets import (
    QFrame, QVBoxLayout, QLabel
)

from .downloadable import ElidedLabel, HoverDownloadButton, button_size, save_file_copy, _safe_name
from .theme import (
    fs,
    DOCK_SURFACE as _SURFACE,
    DOCK_BORDER as _BORDER,
    DOCK_TEXT_2 as _TEXT_2,
    DOCK_TEXT_3 as _TEXT_3,
)

_BADGE_STYLE = (
    "background-color: rgba(0, 0, 0, 160); color: #ffffff;"
    " font-size: {size}px; font-weight: 600; padding: 2px 8px; border-radius: 4px;"
)

# Design tokens — match ChartWidget


class GifWidget(QFrame):
    """Renders an animated GIF inline in the chat transcript.

    Reads gif_path and name from the tool result dict; applies dark styling
    to match ChartWidget. Falls back gracefully if the GIF is missing or
    invalid.
    """

    def __init__(self, data, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet(f"""
            GifWidget {{
                background-color: {_SURFACE};
                border: 1px solid {_BORDER};
                border-radius: 12px;
            }}
        """)
        self.setMaximumWidth(600)

        # Extract name, gif_path, and per-frame labels from result dict
        name = data.get("name") or "Animation"
        gif_path = data.get("gif_path")
        self._gif_path = gif_path
        self._name = name
        # Optional per-frame captions (e.g. ["2020","2021",...]), one per frame
        # in playback order. The toolkit burns them into the file whenever Pillow
        # is installed (the saved GIF then carries them too); only without it are
        # they overlaid here, or every frame would show its caption twice.
        burned = data.get("labels_burned", find_spec("PIL") is not None)
        self._frame_labels = [] if burned else [str(x) for x in (data.get("frame_labels") or [])]
        self._label_overlay = None
        self._paused_badge = None
        self._native_size = None

        # Layout: title label + animation label
        layout = QVBoxLayout()
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        # Title label (muted)
        title_label = ElidedLabel(data.get("name") or QCoreApplication.translate("GifWidget", "Animation"))
        title_label.setStyleSheet(f"color: {_TEXT_2}; font-size: {fs(12)}px;")
        title_label.setContentsMargins(0, 0, button_size(), 0)  # keep clear of the save button
        self.setAccessibleName(title_label.text())

        # Animation label
        animation_label = QLabel()
        animation_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        animation_label.setWordWrap(True)
        animation_label.setMinimumWidth(1)  # the frame is scaled to the card, never the other way round
        animation_label.setStyleSheet(  # scoped, so its tooltip keeps the dock's tooltip style
            f"QLabel {{ background-color: {_SURFACE}; color: {_TEXT_3}; font-size: {fs(12)}px; }}"
        )
        self._animation_label = animation_label

        # Try to load and play the GIF; a file with no readable frame counts as missing.
        movie = QMovie(gif_path) if gif_path and os.path.exists(gif_path) else None
        if movie is not None and movie.isValid() and movie.jumpToFrame(0) and not movie.currentPixmap().isNull():
            self._native_size = movie.currentPixmap().size()
            animation_label.setMovie(movie)
            animation_label.setToolTip(QCoreApplication.translate("GifWidget", "Click to pause or play"))
            # Keep a reference to prevent garbage collection
            self._movie = movie
            if self._frame_labels:
                self._build_label_overlay(animation_label)
                movie.frameChanged.connect(self._on_frame_changed)
            badge = QLabel(QCoreApplication.translate("GifWidget", "Paused"), animation_label)
            badge.setStyleSheet(_BADGE_STYLE.format(size=fs(11)))
            badge.adjustSize()
            badge.hide()
            self._paused_badge = badge
            movie.start()
        else:
            animation_label.setMinimumHeight(fs(64))
            animation_label.setText(QCoreApplication.translate("GifWidget", "Animation no longer available."))
            self._movie = None

        layout.addWidget(title_label)
        layout.addWidget(animation_label)
        layout.addStretch()
        self.setLayout(layout)

        # Save the animated GIF to disk.
        if self._movie is not None:
            HoverDownloadButton(
                self, self._save, tooltip=QCoreApplication.translate("GifWidget", "Save GIF"), persistent=True
            )

    def _build_label_overlay(self, host):
        """Create the per-frame caption overlaid on the animation."""
        overlay = QLabel(host)
        overlay.setTextFormat(Qt.TextFormat.PlainText)
        overlay.setStyleSheet(_BADGE_STYLE.format(size=fs(14)))
        overlay.setText(self._frame_labels[0])
        overlay.adjustSize()
        overlay.show()
        self._label_overlay = overlay
        self._position_label_overlay()

    def _on_frame_changed(self, idx):
        if not self._label_overlay or not self._frame_labels:
            return
        if idx < 0:
            idx = 0
        elif idx >= len(self._frame_labels):
            idx = len(self._frame_labels) - 1
        self._label_overlay.setText(self._frame_labels[idx])
        self._label_overlay.adjustSize()
        self._position_label_overlay()

    def _position_label_overlay(self):
        overlay = self._label_overlay
        host = getattr(self, "_animation_label", None)
        if overlay is None or host is None:
            return
        margin = 8
        # The frame is centred in the label; anchor the caption to the frame, not the label.
        scaled = self._movie.scaledSize() if self._movie is not None else None
        frame_w = scaled.width() if scaled is not None and scaled.isValid() else host.width()
        x = max(0, (host.width() + min(frame_w, host.width())) // 2 - overlay.width() - margin)
        y = max(0, host.height() - overlay.height() - margin)
        overlay.move(x, y)

    def _fit_movie(self):
        """Scale the animation down to the card width; cropping would hide the edges of the study area."""
        if self._movie is None:
            return
        size = self._native_size
        avail = self.width() - 24
        if size.width() > avail > 0:
            size = size.scaled(avail, 100000, Qt.AspectRatioMode.KeepAspectRatio)
        if size != self._movie.scaledSize():
            self._movie.setScaledSize(size)
            self._animation_label.setFixedHeight(size.height())
            self._movie.jumpToNextFrame()  # the frame on screen was decoded at the old size

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_movie()
        self._position_label_overlay()

    def mousePressEvent(self, event):
        if self._movie is not None and event.button() == Qt.MouseButton.LeftButton:
            running = self._movie.state() == QMovie.MovieState.Running
            self._movie.setPaused(running)
            self._paused_badge.setVisible(running)
            self._paused_badge.move(8, 8)
        else:
            super().mousePressEvent(event)

    def _save(self):
        return save_file_copy(self, self._gif_path, _safe_name(self._name, "animation", ".gif"), "GIF (*.gif)")
