"""Reusable hover-to-download affordance for chat response widgets.

A small ``↓`` button is overlaid on the top-right of a host widget and shown
only while the cursor is over the host (or the button itself), or always when
``persistent``. Clicking it runs the host's save callback. Save helpers cover the native format per content type:
text → Markdown, chart/stats widgets → PNG / CSV, GIF → file copy.

Stdlib + PyQGIS only.
"""

import csv
import json as _json
import os
import shutil

from qgis.PyQt.QtCore import QCoreApplication, QEvent, QPoint, Qt, QTimer
from qgis.PyQt.QtGui import QCursor, QPixmap, QRegion
from qgis.PyQt.QtWidgets import QFileDialog, QLabel, QMessageBox, QSizePolicy, QToolButton, QWidget

from .theme import DOCK_BLUE, DOCK_BORDER, DOCK_SUCCESS, DOCK_SURFACE_2, DOCK_TEXT, DOCK_TEXT_2, DOCK_TEXT_4, fs

_BTN_STYLE = f"""
    QToolButton {{
        background-color: {DOCK_SURFACE_2};
        color: {DOCK_TEXT_2};
        border: 1px solid {DOCK_BORDER};
        border-radius: 6px;
        padding: 0px;
    }}
    QToolButton:hover {{
        color: {DOCK_TEXT};
        border-color: {DOCK_TEXT_4};
    }}
    QToolButton:focus {{
        color: {DOCK_TEXT};
        border-color: {DOCK_BLUE};
    }}
    QToolButton[saved="true"] {{
        color: {DOCK_SUCCESS};
        border-color: {DOCK_SUCCESS};
    }}
"""


def button_size():
    """Side of the square save button; hosts keep this much of their top-right corner clear."""
    return fs(13) + 9


def _window(parent):
    # Dialogs parented to a result card inherit its dark stylesheet; the window gives them QGIS's theme.
    return parent.window() if parent is not None else None


class ElidedLabel(QLabel):
    """One-line plain-text label that elides to its width; the full text moves to the tooltip."""

    def __init__(self, text, mode=Qt.TextElideMode.ElideRight, tooltip=None, parent=None):
        super().__init__(text, parent)
        self._full = text
        self._mode = mode
        self._tooltip = tooltip
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setToolTip(tooltip or "")

    def setStyleSheet(self, sheet):
        # Bare declarations also restyle this label's tooltip: its light text lands on the platform's pale tip.
        super().setStyleSheet(sheet if "{" in sheet else f"QLabel {{ {sheet} }}")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        shown = self.fontMetrics().elidedText(self._full, self._mode, self.contentsRect().width())
        self.setText(shown)
        self.setToolTip(self._tooltip or (self._full if shown != self._full else ""))


class HoverDownloadButton(QToolButton):
    """A ``↓`` button overlaid top-right of ``host``, visible on hover.

    ``on_click`` is a no-argument callable invoked when the button is pressed.
    When it returns the saved path (as the ``save_*`` helpers do) the button
    confirms the save for a moment. ``persistent`` keeps the button visible, so
    it is reachable by keyboard and on touch; the host must then keep its own
    content out of the top-right 28 px.
    The button is an absolutely-positioned child (not part of any layout), so
    it never affects the host's geometry.
    """

    def __init__(self, host, on_click, tooltip=None, persistent=False):
        super().__init__(host)
        self._host = host
        self._on_click = on_click
        self._persistent = persistent
        self._tip = QCoreApplication.translate("Downloadable", "Download") if tooltip is None else tooltip
        self.setText("↓")  # in every UI font, unlike the "arrow to bar" glyph
        self.setToolTip(self._tip)
        self.setAccessibleName(self._tip)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(_BTN_STYLE + f"QToolButton {{ font-size: {fs(13)}px; }}")
        self.setFixedSize(button_size(), button_size())
        self.clicked.connect(self._run)
        self.setVisible(persistent)
        host.installEventFilter(self)
        self._reposition()

    def _run(self):
        self._show_saved(False, self._tip)  # a confirmation still showing belongs to the previous save
        saved = self._on_click()
        if isinstance(saved, str) and saved:
            self._show_saved(True, QCoreApplication.translate("Downloadable", "Saved to {name}").format(
                name=os.path.basename(saved)
            ))
            QTimer.singleShot(2500, self._reset)

    def _reset(self):
        try:
            self._show_saved(False, self._tip)
        except RuntimeError:  # host closed while the confirmation was showing
            pass

    def _show_saved(self, saved, tip):
        self.setText("✓" if saved else "↓")
        self.setToolTip(tip)
        self.setAccessibleDescription(tip if saved else "")
        self.setProperty("saved", saved)
        self.style().unpolish(self)
        self.style().polish(self)

    def eventFilter(self, obj, event):
        if obj is self._host:
            etype = event.type()
            if etype == QEvent.Type.Enter:
                self._reposition()
                self.show()
                self.raise_()
            elif etype == QEvent.Type.Leave:
                # Keep visible if the cursor merely moved onto the button.
                pt = self._host.mapFromGlobal(QCursor.pos())
                if not self._persistent and not self.geometry().contains(pt):
                    self.hide()
            elif etype == QEvent.Type.Resize:
                self._reposition()
        return False

    def _reposition(self):
        margin = 6
        x = max(0, self._host.width() - self.width() - margin)
        self.move(x, margin)


# --------------------------------------------------------------------------- #
# Save helpers — each opens a Save dialog and writes the chosen format.        #
# --------------------------------------------------------------------------- #

def _ask_path(parent, default_name, file_filter):
    path, _ = QFileDialog.getSaveFileName(
        _window(parent), QCoreApplication.translate("Downloadable", "Save"), default_name, file_filter
    )
    return path


def _safe_name(text, fallback, suffix):
    """Build a filesystem-friendly default filename from arbitrary text.

    When the first line is machine-readable JSON (e.g. a leaked tool_calls
    protocol), sanitizing it yields an unreadable wall of underscores
    (``__type___tool_calls___...``). Detect that case and use the clean
    fallback instead. Prose and markdown never parse as JSON, so this only
    fires on actual JSON.
    """
    first_line = (text or "").strip().split("\n", 1)[0]
    if _looks_like_json(first_line):
        return f"{fallback}{suffix}"
    base = "".join(c if (c.isalnum() or c in " -_") else "_" for c in first_line).strip()
    base = base.replace(" ", "_") or fallback
    return f"{base[:60]}{suffix}"


def _looks_like_json(text):
    """True if *text* is (or begins with) a JSON object or array."""
    s = text.lstrip()
    if not s or s[0] not in "{[":
        return False
    try:
        _json.JSONDecoder().raw_decode(s)
        return True
    except (ValueError, _json.JSONDecodeError):
        return False


def _warn_failed(parent, path, exc):
    QMessageBox.warning(
        _window(parent),
        QCoreApplication.translate("Downloadable", "Save failed"),
        QCoreApplication.translate("Downloadable", "Could not save to {path}.\n{reason}").format(
            path=path, reason=exc.strerror or str(exc)
        ),
    )


# Every save_* helper returns the saved path, or None when cancelled or failed.

def save_text(parent, text, default_name="response.md"):
    """Save markdown/plain text to a .md (or .txt) file."""
    path = _ask_path(parent, default_name, QCoreApplication.translate("Downloadable", "Markdown (*.md);;Text (*.txt)"))
    if not path:
        return None
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text or "")
    except OSError as exc:
        return _warn_failed(parent, path, exc)
    return path


def save_widget_png(parent, widget, default_name="chart.png"):
    """Snapshot a widget to a PNG image at 2x, without its window background."""
    path = _ask_path(parent, default_name, QCoreApplication.translate("Downloadable", "PNG image (*.png)"))
    if not path:
        return None
    if not path.lower().endswith(".png"):
        path += ".png"
    # Hide any overlay download buttons so they are not baked into the snapshot.
    overlays = [b for b in widget.findChildren(HoverDownloadButton) if not b.isHidden()]
    for btn in overlays:
        btn.hide()
    try:
        pixmap = QPixmap(widget.size() * 2)
        pixmap.setDevicePixelRatio(2)
        pixmap.fill(Qt.GlobalColor.transparent)
        widget.render(pixmap, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    finally:
        for btn in overlays:
            btn.show()
    if not pixmap.save(path, "PNG"):
        QMessageBox.warning(
            _window(parent),
            QCoreApplication.translate("Downloadable", "Save failed"),
            QCoreApplication.translate("Downloadable", "Could not write PNG image."),
        )
        return None
    return path


def save_csv(parent, rows, default_name="data.csv"):
    """Save an iterable of row-iterables as CSV."""
    path = _ask_path(parent, default_name, QCoreApplication.translate("Downloadable", "CSV (*.csv)"))
    if not path:
        return None
    if not path.lower().endswith(".csv"):
        path += ".csv"
    try:
        with open(path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            for row in rows:
                writer.writerow(row)
    except OSError as exc:
        return _warn_failed(parent, path, exc)
    return path


def save_file_copy(parent, src_path, default_name, file_filter):
    """Copy an existing file (e.g. a temp GIF) to a user-chosen location."""
    if not src_path or not os.path.exists(src_path):
        QMessageBox.warning(
            _window(parent),
            QCoreApplication.translate("Downloadable", "Save failed"),
            QCoreApplication.translate("Downloadable", "The source file is no longer available."),
        )
        return None
    path = _ask_path(parent, default_name, file_filter)
    if not path:
        return None
    try:
        shutil.copyfile(src_path, path)
    except OSError as exc:
        return _warn_failed(parent, path, exc)
    return path
