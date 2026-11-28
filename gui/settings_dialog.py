"""Settings dialog — styled to match the AskUser/permission card aesthetic.

Three connection modes:
  1. API key       — pick a built-in provider or custom endpoint.
  2. Custom endpoint — any OpenAI- or Anthropic-compatible server.
  3. CLI Agent     — delegate to an installed local agent CLI.
"""

import os
import re
from html import escape

from qgis.PyQt.QtCore import QCoreApplication, QEvent, QPointF, QRect, QRectF, QSize, Qt, QThread, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPen, QPixmap
from qgis.PyQt.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

from .. import config as config_mod
from ..backends.feedback import exception_feedback
from .agent_logos import AGENT_LOGOS
from .backend_feedback import display_backend_feedback
from ..backends.cli_backend import CLI_AGENT_CATALOG, _agent_id_for_binary_path
from ..backends import providers
from .theme import (
    TOOLTIP_QSS,
    chevron_icon,
    clamp_font_scale,
    fs,
    set_font_scale,
    ui_font,
    DIALOG_SURFACE as _SURFACE,
    DIALOG_SURFACE_2 as _SURFACE_2,
    DIALOG_SURFACE_HOV as _SURFACE_HOV,
    DIALOG_INPUT_BG as _INPUT_BG,
    DIALOG_BORDER as _BORDER,
    DIALOG_BORDER_SOFT as _BORDER_SOFT,
    DIALOG_TEXT as _TEXT,
    DIALOG_TEXT_2 as _TEXT_2,
    DIALOG_TEXT_3 as _TEXT_3,
    DIALOG_ACCENT as _ACCENT,
    DIALOG_ACCENT_HOV as _ACCENT_HOV,
    DIALOG_BLUE as _BLUE,
    DOCK_TEXT_4 as _TEXT_4,
    DIALOG_WARN as _WARN,
    DIALOG_SUCCESS as _SUCCESS,
    DIALOG_DANGER as _DANGER,
)

# ── Mode / agent constants ────────────────────────────────────────────────────
_MODE_IDS = (config_mod.MODE_API_KEY, config_mod.MODE_CUSTOM, config_mod.MODE_CLI_TOOL)
_FORMAT_IDS = ("openai", "anthropic")


# ── Fonts ─────────────────────────────────────────────────────────────────────
def _mono(size=12, weight=None):
    """Interface font (the QGIS UI sans) at ``size`` px.

    Historical name: the dialog used JetBrains Mono everywhere; it now follows
    monocode and keeps monospace for code only.
    """
    return ui_font(size, weight)


# ── Stylesheets ───────────────────────────────────────────────────────────────
# The dialog itself only gets an ID-scoped background: anything broader would cascade into the
# QMessageBox / QFileDialog it raises. The rest is set on its two panes (rail and content).
_DIALOG_SS = f"QDialog#AgenticGisSettings {{ background: {_SURFACE}; }}"

_PANE_SS = (
    f"QWidget {{ color: {_TEXT}; }}"
    + TOOLTIP_QSS +
    f"QScrollArea {{ background: transparent; border: none; }}"
    f"QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}"
    f"QScrollBar:horizontal {{ background: transparent; height: 8px; margin: 2px; }}"
    f"QScrollBar::handle {{ background: {_TEXT_4}; border-radius: 3px; min-height: 24px; min-width: 24px; }}"
    f"QScrollBar::handle:hover {{ background: {_TEXT_3}; }}"
    f"QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}"
)

_INPUT_SS = (
    f"QLineEdit {{"
    f"  background: {_INPUT_BG}; color: {_TEXT};"
    f"  border: 1px solid {_TEXT_4}; border-radius: 6px;"
    f"  padding: 4px 8px; min-height: 18px;"
    f"  selection-background-color: {_BLUE};"
    f"}}"
    f"QLineEdit:focus {{ border-color: {_BLUE}; }}"
    f"QLineEdit:disabled {{ color: {_TEXT_3}; }}"
)

_COMBO_SS = (
    f"QComboBox {{"
    f"  background: {_INPUT_BG}; color: {_TEXT};"
    f"  border: 1px solid {_TEXT_4}; border-radius: 6px; padding: 4px 8px; min-height: 18px;"
    f"}}"
    f"QComboBox:hover {{ border-color: {_TEXT_3}; }}"
    f"QComboBox:focus {{ border-color: {_BLUE}; }}"
    f"QComboBox::drop-down {{ border: none; width: 18px; }}"
    f"QComboBox QAbstractItemView {{"
    f"  background: {_SURFACE_2}; color: {_TEXT}; border: 1px solid {_BORDER};"
    f"  selection-background-color: {_SURFACE_HOV}; outline: none; padding: 4px;"
    f"}}"
)


class _Combo(QComboBox):
    """QComboBox that paints its own chevron (a stylesheet arrow would need an image file)."""

    def paintEvent(self, event):
        super().paintEvent(event)
        size = fs(10)
        painter = QPainter(self)
        chevron_icon(_TEXT_3, size).paint(
            painter, QRect(self.width() - size - 12, (self.height() - size) // 2, size + 4, size)
        )
        painter.end()


# Agent picker: a row of icon tiles instead of a text list.
_AGENT_TILES_SS = (
    f"QListWidget {{ background: transparent; border: none; outline: none; }}"
    f"QListWidget::item {{ color: {_TEXT_2}; border: 1px solid transparent; border-radius: 8px; }}"
    f"QListWidget::item:hover {{ background: {_SURFACE_HOV}; }}"
    f"QListWidget::item:selected {{ background: {_BORDER}; color: {_TEXT}; }}"
    f"QListWidget::item:focus {{ border-color: {_BLUE}; }}"
)


class _TileList(QListWidget):
    """Wrapping icon grid whose height always fits its visible tiles (no scrollbars)."""

    def __init__(self, tile=None, parent=None):
        super().__init__(parent)
        tile = tile or QSize(fs(92), fs(74))   # follows the font scale, or labels clip
        self._tile = tile
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setWordWrap(True)
        self.setIconSize(QSize(fs(36), fs(36)))
        self.setGridSize(tile)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def fit(self):
        shown = sum(1 for i in range(self.count()) if not self.item(i).isHidden())
        per_row = max(1, self.viewport().width() // self._tile.width())
        rows = max(1, -(-shown // per_row))
        self.setFixedHeight(rows * self._tile.height() + 4)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()


def _agent_logo_renderer(agent_id, installed):
    """QSvgRenderer for the agent's brand mark, or None (no logo / no QtSvg)."""
    entry = AGENT_LOGOS.get(agent_id)
    if not entry:
        return None
    try:
        from qgis.PyQt.QtCore import QByteArray
        from qgis.PyQt.QtSvg import QSvgRenderer
    except ImportError:
        return None
    tint, svg = entry
    if tint:
        color = tint if installed else _TEXT_3
        if QColor(color).lightness() < 60:
            color = _TEXT  # near-black marks would vanish on the dark tile
        svg = svg.replace("currentColor", color)
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    return renderer if renderer.isValid() else None


def _agent_icon(agent_id, label, in_use=False, installed=True, size=36):
    """Agent badge: brand mark (or two-letter monogram) on a disc, green ring when in use."""
    ratio = 2
    pix = QPixmap(size * ratio, size * ratio)
    pix.setDevicePixelRatio(ratio)
    pix.fill(QColor(0, 0, 0, 0))
    logo = _agent_logo_renderer(agent_id, installed)
    hue = sum(ord(c) * (i + 1) for i, c in enumerate(agent_id)) % 360
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QColor(_SUCCESS) if in_use else QColor(0, 0, 0, 0))
    painter.setBrush(QColor(_SURFACE_HOV) if logo else QColor.fromHsl(hue, 70 if installed else 0, 70))
    inset = 2 if in_use else 1
    painter.drawEllipse(QRectF(inset, inset, size - 2 * inset, size - 2 * inset))
    if logo:
        pad = size * 0.2
        if not installed:
            painter.setOpacity(0.45)  # full-colour marks can't be tinted grey
        logo.render(painter, QRectF(pad, pad, size - 2 * pad, size - 2 * pad))
        painter.setOpacity(1.0)
    else:
        painter.setPen(QColor(_TEXT if installed else _TEXT_3))
        painter.setFont(_mono(12, QFont.Weight.DemiBold))
        letters = (label.split() or ["?"])[0][:2].title()
        painter.drawText(QRectF(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, letters)
    painter.end()
    return QIcon(pix)


def _glyph_pixmap(size):
    ratio = 2
    pix = QPixmap(size * ratio, size * ratio)
    pix.setDevicePixelRatio(ratio)
    pix.fill(QColor(0, 0, 0, 0))
    return pix


def _dot_icon(color, size):
    """Filled dot: marks the active connection tab."""
    pix = _glyph_pixmap(size)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    painter.drawEllipse(QRectF(1, 1, size - 2, size - 2))
    painter.end()
    return QIcon(pix)


def _eye_icon(crossed, size=16):
    """Eye (show the key) or crossed-out eye (hide it) for a password field's action."""
    pix = _glyph_pixmap(size)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor(_TEXT_2), 1.3))
    painter.drawEllipse(QRectF(1.5, 4.5, size - 3, size - 9))
    painter.setBrush(QColor(_TEXT_2))
    painter.drawEllipse(QRectF(size / 2 - 2, size / 2 - 2, 4, 4))
    if crossed:
        painter.drawLine(QPointF(3, size - 3), QPointF(size - 3, 3))
    painter.end()
    return QIcon(pix)


# Segmented control: a pill track with the selected segment raised.
_TAB_SS = (
    f"QTabBar {{ background: transparent; }}"
    f"QTabBar::tab {{"
    f"  background: transparent; color: {_TEXT_3}; border: none;"
    f"  border-radius: 6px; padding: 5px 12px; margin: 2px;"
    f"}}"
    f"QTabBar::tab:hover:!selected {{ color: {_TEXT}; }}"
    f"QTabBar::tab:selected {{ background: {_BORDER}; color: {_TEXT}; }}"
)

_RAIL_SS = (
    f"QListWidget {{ background: transparent; border: none; outline: none; }}"
    f"QListWidget::item {{ color: {_TEXT_3}; padding: 6px 8px; border: 1px solid transparent;"
    f" border-radius: 6px; margin: 1px 0; }}"
    f"QListWidget::item:hover {{ background: {_SURFACE_2}; color: {_TEXT}; }}"
    f"QListWidget::item:selected {{ background: {_SURFACE_HOV}; color: {_TEXT}; }}"
    f"QListWidget::item:focus {{ border-color: {_BLUE}; }}"
)

# Every button shows keyboard focus as a blue border (the native focus box is switched off).
_BTN_PRIMARY_SS = (
    f"QPushButton {{"
    f"  background: {_ACCENT}; color: {_SURFACE}; outline: none;"
    f"  border: none; border-radius: 6px; padding: 6px 16px; font-weight: 600;"
    f"}}"
    f"QPushButton:hover {{ background: {_ACCENT_HOV}; }}"
    f"QPushButton:pressed {{ background: {_TEXT_2}; }}"
    f"QPushButton:focus {{ border: 2px solid {_BLUE}; padding: 4px 14px; }}"
    f"QPushButton:disabled {{ background: {_BORDER}; color: {_TEXT_3}; }}"
)

_BTN_SECONDARY_SS = (
    f"QPushButton {{"
    f"  background: transparent; color: {_TEXT_2}; outline: none;"
    f"  border: 1px solid {_BORDER}; border-radius: 6px; padding: 6px 16px;"
    f"}}"
    f"QPushButton:hover {{ background: {_SURFACE_2}; color: {_TEXT}; }}"
    f"QPushButton:focus {{ border-color: {_BLUE}; }}"
)

_BTN_GHOST_SS = (
    f"QPushButton {{"
    f"  background: transparent; color: {_TEXT_2}; outline: none;"
    f"  border: 1px solid {_BORDER}; border-radius: 6px; padding: 4px 10px;"
    f"}}"
    f"QPushButton:hover {{ background: {_SURFACE_HOV}; color: {_TEXT}; }}"
    f"QPushButton:focus {{ border-color: {_BLUE}; }}"
    f"QPushButton:disabled {{ color: {_TEXT_4}; border-color: {_BORDER_SOFT}; }}"
)


# ── Widget factories ──────────────────────────────────────────────────────────
def _inp(widget):
    widget.setFont(_mono(12))
    widget.setStyleSheet(_INPUT_SS)
    return widget


def _cmb(widget):
    widget.setFont(_mono(12))
    widget.setStyleSheet(_COMBO_SS)
    # The popup's frame (strips above and below the list) only takes a rule set on the popup
    # itself; from the combo's sheet it kept the light QGIS palette around the dark list.
    widget.view().window().setStyleSheet(f"QComboBoxPrivateContainer {{ background: {_SURFACE_2}; }}")
    return widget


def _key_field():
    """``(row layout, QLineEdit, show/hide button)`` for a masked API key.

    The eye is a real button after the field in the tab order (Space toggles it), not an
    action inside the field: that one could only be reached with the mouse.
    """
    edit = _inp(QLineEdit())
    edit.setEchoMode(QLineEdit.EchoMode.Password)
    eye = _ghost_btn("")
    eye.setStyleSheet(_BTN_GHOST_SS + "QPushButton { padding: 4px 5px; }")
    eye.setIconSize(QSize(16, 16))
    edit.setMinimumWidth(fs(260) - 34)   # field + gap + button line up with the other fields

    def show_state():
        shown = edit.echoMode() == QLineEdit.EchoMode.Normal
        label = (QCoreApplication.translate("SettingsDialog", "Hide key") if shown
                 else QCoreApplication.translate("SettingsDialog", "Show key"))
        eye.setIcon(_eye_icon(shown))
        eye.setToolTip(label)
        eye.setAccessibleName(label)

    def toggle(_checked=False):
        hidden = edit.echoMode() == QLineEdit.EchoMode.Password
        edit.setEchoMode(QLineEdit.EchoMode.Normal if hidden else QLineEdit.EchoMode.Password)
        show_state()

    show_state()
    eye.clicked.connect(toggle)
    row = QHBoxLayout()
    row.setSpacing(6)
    row.addWidget(edit, 1)
    row.addWidget(eye)
    return row, edit, eye


def _short_error(err):
    """One short line for a status label; never the provider's raw response body.

    HTTP errors arrive as ``HTTP <code>: <JSON body>``, and that body can echo part of the key.
    """
    text = str(display_backend_feedback(err) or "").strip()
    match = re.match(r"HTTP (\d{3})\b", text)
    if not match:
        line = text.splitlines()[0] if text else ""
        return line if len(line) <= 160 else line[:159] + "…"
    code = int(match.group(1))
    if code in (401, 403):
        template = QCoreApplication.translate("SettingsDialog", "the API key was not accepted (HTTP {code}).")
    elif code == 404:
        template = QCoreApplication.translate(
            "SettingsDialog", "nothing was found at this address (HTTP {code}). Check the base URL."
        )
    elif code == 429:
        template = QCoreApplication.translate(
            "SettingsDialog", "too many requests, or no quota left (HTTP {code}). Try again later."
        )
    elif code >= 500:
        template = QCoreApplication.translate(
            "SettingsDialog", "the server had a problem (HTTP {code}). Try again later."
        )
    else:
        template = QCoreApplication.translate("SettingsDialog", "the server refused the request (HTTP {code}).")
    return template.format(code=code)


def _plugin_version():
    try:
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "metadata.txt")
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("version="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


class _ModelPickerWidget(QWidget):
    """Select2-style model picker.

    Shows the selected model in a styled button. On click, drops a popup
    with a search field and a scrollable list — the active model pinned at
    the top with a coloured badge, the rest sorted alphabetically.
    Typing filters in real time; pressing Enter or clicking an item selects
    it. If no list entry matches, pressing Enter saves the typed text as a
    custom model name.
    """

    modelChanged = pyqtSignal(str)

    _POPUP_SS = (
        f"QFrame#ModelPopup {{"
        f"  background: {_SURFACE_2}; border: 1px solid {_BORDER};"
        f"  border-radius: 10px;"
        f"}}"
        f"QLineEdit {{"
        f"  background: {_SURFACE_2}; color: {_TEXT};"
        f"  border: none; border-bottom: 1px solid {_BORDER_SOFT};"
        f"  border-top-left-radius: 7px; border-top-right-radius: 7px;"
        f"  border-bottom-left-radius: 0; border-bottom-right-radius: 0;"
        f"  padding: 7px 10px;"
        f"}}"
        f"QListWidget {{"
        f"  background: transparent; color: {_TEXT};"
        f"  border: none; outline: none;"
        f"}}"
        f"QListWidget::item {{ padding: 6px 10px; border-radius: 4px; }}"
        f"QListWidget::item:hover {{ background: {_SURFACE_HOV}; }}"
        f"QListWidget::item:selected {{"
        f"  background: {_BORDER}; color: {_TEXT};"
        f"}}"
        f"QScrollBar:vertical {{"
        f"  background: {_INPUT_BG}; width: 5px; margin: 0;"
        f"}}"
        f"QScrollBar::handle:vertical {{"
        f"  background: {_TEXT_4}; border-radius: 2px; min-height: 16px;"
        f"}}"
        f"QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}"
        + TOOLTIP_QSS   # the popup is a child of the dialog, outside the two styled panes
    )

    def __init__(self, placeholder=None, parent=None):
        super().__init__(parent)
        self._placeholder = (
            QCoreApplication.translate("SettingsDialog", "Select or type a model name")
            if placeholder is None else placeholder
        )
        self._models = []    # full sorted list returned by the API
        self._active = ""    # model id currently saved in config
        self._selected = ""  # what the user has chosen or typed
        self._popup = None
        self._build()

    def _build(self):
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self._btn = QPushButton()
        self._btn.setFont(_mono(12))
        self._btn.setCursor(Qt.CursorShape.PointingHandCursor)
        # Ignored: the field keeps its width and elides, instead of growing with a long model id.
        self._btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._btn.clicked.connect(self._toggle_popup)
        self._refresh_btn()
        lay.addWidget(self._btn)

    def _refresh_btn(self):
        text = self._selected
        is_active = bool(text and text == self._active)
        display = (text + "  ●") if is_active else (text or self._placeholder)
        color = _TEXT if text else _TEXT_3
        room = max(0, self._btn.width() - 42)   # stylesheet padding (8 + 30) and borders
        # Model ids differ at both ends, so they are cut in the middle; the placeholder at the end.
        mode = Qt.TextElideMode.ElideMiddle if text else Qt.TextElideMode.ElideRight
        self._btn.setText(self._btn.fontMetrics().elidedText(display, mode, room))
        tip = text
        if is_active:
            tip += "\n" + QCoreApplication.translate(
                "SettingsDialog", "{mark} marks the model that is saved now."
            ).format(mark="●")
        self._btn.setToolTip(tip)
        self._btn.setAccessibleDescription(text)
        self._btn.setStyleSheet(
            f"QPushButton {{"
            f"  background: {_INPUT_BG}; color: {color}; outline: none;"
            f"  border: 1px solid {_TEXT_4}; border-radius: 6px;"
            f"  padding: 4px 30px 4px 8px; text-align: left; min-height: 18px;"
            f"}}"
            f"QPushButton:hover, QPushButton:focus {{ border-color: {_BLUE}; }}"
            f"QPushButton::menu-indicator {{ width: 0; }}"
        )
        # Chevron overlay: a child label kept above the button, at its right edge
        if not hasattr(self, "_arrow_lbl"):
            size = fs(10)
            self._arrow_lbl = QLabel(self)
            self._arrow_lbl.setPixmap(chevron_icon(_TEXT_3, size).pixmap(size + 4, size))
            self._arrow_lbl.setStyleSheet("background: transparent;")
            self._arrow_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._arrow_lbl.adjustSize()
        geom = self._btn.geometry()
        self._arrow_lbl.move(
            geom.right() - self._arrow_lbl.width() - 8,
            geom.center().y() - self._arrow_lbl.height() // 2,
        )
        self._arrow_lbl.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh_btn()

    # ── public API ────────────────────────────────────────────────────────────
    def setModels(self, models, keep_current=True):
        self._models = sorted(models) if models else []
        if not keep_current:
            self._selected = ""
        if self._popup:
            self._rebuild_list()

    def setActive(self, model_id):
        self._active = model_id or ""
        self._refresh_btn()

    def currentText(self):
        return self._selected

    def setCurrentText(self, text):
        self._selected = text or ""
        self._refresh_btn()

    # ── popup ─────────────────────────────────────────────────────────────────
    def _toggle_popup(self):
        if self._popup and self._popup.isVisible():
            self._close_popup()
        else:
            self._open_popup()

    def _open_popup(self):
        popup = QFrame(self.window(), Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        popup.setObjectName("ModelPopup")
        popup.setStyleSheet(self._POPUP_SS)
        popup.setFixedWidth(max(self._btn.width(), fs(320)))

        vlay = QVBoxLayout(popup)
        vlay.setContentsMargins(0, 0, 0, 6)
        vlay.setSpacing(0)

        search = QLineEdit()
        search.setFont(_mono(12))
        search.setPlaceholderText(QCoreApplication.translate("SettingsDialog", "Search models or type a custom name…"))
        vlay.addWidget(search)

        lst = QListWidget()
        lst.setFont(_mono(12))
        lst.setMaximumHeight(240)
        lst.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)   # long ids are elided
        vlay.addWidget(lst)

        self._popup = popup
        popup._search = search
        popup._list = lst

        self._rebuild_list()

        # Right-aligned with the field, so the wider popup stays over the dialog.
        pos = self._btn.mapToGlobal(self._btn.rect().bottomRight())
        popup.move(pos.x() - popup.width() + 1, pos.y())
        popup.show()
        search.setFocus()
        search.installEventFilter(self)   # Up/Down move through the list

        search.textChanged.connect(self._rebuild_list)
        search.returnPressed.connect(self._commit_search)
        lst.itemPressed.connect(self._pick_item)
        lst.itemActivated.connect(self._pick_item)

    def _close_popup(self):
        if self._popup:
            self._popup.hide()
            self._popup.deleteLater()
            self._popup = None

    def _rebuild_list(self, query=None):
        if not self._popup:
            return
        if query is None:
            query = self._popup._search.text()
        lst = self._popup._list
        lst.clear()
        q = query.strip().lower()
        metrics = QFontMetrics(_mono(12, QFont.Weight.DemiBold))
        room = self._popup.width() - 34   # item padding (2 x 10), scrollbar, frame

        def _entry(model_id):
            it = QListWidgetItem(metrics.elidedText(f"  {model_id}", Qt.TextElideMode.ElideMiddle, room))
            it.setData(Qt.ItemDataRole.UserRole, model_id)
            it.setToolTip(model_id)
            return it

        # Section header helper
        def _header(text):
            it = QListWidgetItem(text)
            it.setFont(_mono(10, QFont.Weight.DemiBold))
            it.setForeground(QColor(_TEXT_3))
            it.setFlags(Qt.ItemFlag.NoItemFlags)  # not selectable
            return it

        # ── Active model pinned at top ────────────────────────────────────
        if self._active:
            if not q or q in self._active.lower():
                lst.addItem(_header("  " + QCoreApplication.translate("SettingsDialog", "ACTIVE")))
                it = _entry(self._active)
                it.setForeground(QColor(_BLUE))
                it.setFont(_mono(12, QFont.Weight.DemiBold))
                lst.addItem(it)

        # ── Available models ──────────────────────────────────────────────
        filtered = [
            m for m in self._models
            if m != self._active and (not q or q in m.lower())
        ]
        if filtered:
            lst.addItem(_header("  " + QCoreApplication.translate("SettingsDialog", "AVAILABLE")))
            for m in filtered:
                lst.addItem(_entry(m))

        # ── Custom entry hint when nothing matches ────────────────────────
        if q and not self._active_matches(q) and not filtered:
            lst.addItem(_header("  " + QCoreApplication.translate("SettingsDialog", "CUSTOM")))
            it = QListWidgetItem("  " + QCoreApplication.translate(
                "SettingsDialog", 'Use "{model}"'
            ).format(model=query.strip()))
            it.setData(Qt.ItemDataRole.UserRole, query.strip())
            it.setForeground(QColor(_TEXT_2))
            lst.addItem(it)

    def _active_matches(self, q):
        return bool(self._active and q and q in self._active.lower())

    def eventFilter(self, obj, event):
        """Up/Down in the search box walk the selectable rows of the list."""
        if (self._popup and obj is self._popup._search and event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up)):
            lst = self._popup._list
            step = 1 if event.key() == Qt.Key.Key_Down else -1
            row = lst.currentRow() + step
            while 0 <= row < lst.count() and not lst.item(row).data(Qt.ItemDataRole.UserRole):
                row += step   # skip section headers
            if 0 <= row < lst.count():
                lst.setCurrentRow(row)
            return True
        return super().eventFilter(obj, event)

    def _commit_search(self):
        """Enter pressed in the search box: pick the highlighted row, else the top one, else the typed text."""
        if not self._popup:
            return
        lst = self._popup._list
        if lst.currentItem() is not None and lst.currentItem().data(Qt.ItemDataRole.UserRole):
            self._apply(lst.currentItem().data(Qt.ItemDataRole.UserRole))
            return
        # Find first selectable item
        for i in range(lst.count()):
            it = lst.item(i)
            if it.flags() & Qt.ItemFlag.ItemIsEnabled and it.data(Qt.ItemDataRole.UserRole):
                self._apply(it.data(Qt.ItemDataRole.UserRole))
                return
        # Fall back to raw typed text
        typed = self._popup._search.text().strip()
        if typed:
            self._apply(typed)

    def _pick_item(self, item):
        val = item.data(Qt.ItemDataRole.UserRole)
        if val:
            self._apply(val)

    def _apply(self, model_id):
        self._selected = model_id
        self._refresh_btn()
        self.modelChanged.emit(self._selected)
        self._close_popup()


# ── Background tasks ─────────────────────────────────────────────────────────
class _BgTask(QThread):
    """Runs ``fn()`` off the UI thread; emits ``done(result, error)``."""

    done = pyqtSignal(object, object)

    def __init__(self, fn):
        super().__init__()
        self._fn = fn

    def run(self):
        try:
            result, err = self._fn(), ""
        except Exception as exc:  # noqa: BLE001
            result, err = None, exception_feedback(exc, include_type=True)
        self.done.emit(result, err)


# Running tasks are held here, not by the dialog, so closing the dialog
# mid-scan can't destroy a QThread that is still running.
_LIVE_TASKS = set()
_SPINNER = "◐◓◑◒"   # braille spinner frames fell back to a faint two-dot glyph


def _label_ss(color):
    """Sheet for a coloured label.

    The tooltip rule has to follow in the same sheet: a tooltip is itself a QLabel, so it would
    take the label's colour and transparent background (light text on a white tooltip).
    """
    return f"QLabel {{ color: {color}; background: transparent; }}" + TOOLTIP_QSS


def _lbl(text, color=_TEXT_2, size=12, italic=False):
    w = QLabel(text)
    f = _mono(size)
    if italic:
        f.setItalic(True)
    w.setFont(f)
    w.setStyleSheet(_label_ss(color))
    return w


def _ghost_btn(text):
    b = QPushButton(text)
    b.setFont(_mono(12))
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setStyleSheet(_BTN_GHOST_SS)
    return b


class _Toggle(QCheckBox):
    """Pill switch (monocode style) that keeps the QCheckBox API."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(36, 20)

    def sizeHint(self):
        return QSize(36, 20)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(_BLUE if self.isChecked() else _BORDER))
        p.drawRoundedRect(QRectF(0, 0, 36, 20), 10, 10)
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(QRectF(18 if self.isChecked() else 2, 2, 16, 16))
        if self.hasFocus():   # keyboard focus ring; the track is blue when on, so the ring is not
            p.setPen(QPen(QColor(_TEXT), 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(QRectF(0.75, 0.75, 34.5, 18.5), 9.25, 9.25)
        p.end()


class _Card(QFrame):
    """Settings card: rounded surface holding rows split by hairlines.

    A row is ``label + description`` on the left and a control on the right;
    ``add_widget`` adds a full-width block (lists, notes).
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SettingsCard")
        self.setStyleSheet(
            f"QFrame#SettingsCard {{ background: {_SURFACE_2}; border: 1px solid {_BORDER_SOFT};"
            f" border-radius: 12px; }}"
        )
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(0)

    def _new_row(self):
        row = QFrame()
        row.setObjectName("SettingsRow")
        divider = f"border-top: 1px solid {_BORDER_SOFT};" if self._lay.count() else ""
        row.setStyleSheet(f"QFrame#SettingsRow {{ background: transparent; border: none; {divider} }}")
        self._lay.addWidget(row)
        return row

    def add_row(self, label, description=None, control=None, stretch_control=False):
        """Add a row; ``label``/``description`` may be text or a ready QLabel."""
        row = self._new_row()
        h = QHBoxLayout(row)
        h.setContentsMargins(16, 12, 16, 12)
        h.setSpacing(20)
        left = QVBoxLayout()
        left.setSpacing(3)
        title = label if isinstance(label, QLabel) else _lbl(label, color=_TEXT, size=13)
        title.setFont(_mono(13, QFont.Weight.Medium))
        title.setWordWrap(True)
        left.addWidget(title)
        if description is not None:
            desc = description if isinstance(description, QLabel) else _lbl(description, color=_TEXT_3)
            desc.setWordWrap(True)
            # Ignored width: a long unbreakable word (URL, error text) is clipped by the label
            # instead of widening the whole page and pushing the controls off the edge.
            policy = desc.sizePolicy()   # keeps the height-for-width flag set by setWordWrap
            policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
            desc.setSizePolicy(policy)
            left.addWidget(desc)
        h.addLayout(left, 1)
        if control is not None:
            holder = QHBoxLayout()
            holder.setSpacing(6)
            holder.addStretch(0 if stretch_control else 1)
            if isinstance(control, QWidget):
                holder.addWidget(control, 1 if stretch_control else 0)
                widgets = [control]
            else:
                holder.addLayout(control, 1 if stretch_control else 0)
                widgets = [control.itemAt(i).widget() for i in range(control.count())]
            for widget in widgets:   # buttons are named by their own text or tooltip
                if widget is not None and not isinstance(widget, QPushButton):
                    widget.setAccessibleName(title.text())
            h.addLayout(holder, 1 if stretch_control else 0)
        return row

    def add_widget(self, widget, margins=(16, 12, 16, 12)):
        row = self._new_row()
        v = QVBoxLayout(row)
        v.setContentsMargins(*margins)
        v.addWidget(widget)
        return row


def _group_header(title, description=""):
    """Section title + muted description shown above a card."""
    box = QWidget()
    v = QVBoxLayout(box)
    v.setContentsMargins(2, 0, 2, 2)
    v.setSpacing(3)
    t = _lbl(title, color=_TEXT, size=14)
    t.setFont(_mono(14, QFont.Weight.DemiBold))
    v.addWidget(t)
    if description:
        d = _lbl(description, color=_TEXT_3)
        d.setWordWrap(True)
        v.addWidget(d)
    return box


# ── Main dialog ───────────────────────────────────────────────────────────────
class SettingsDialog(QDialog):
    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle(QCoreApplication.translate("SettingsDialog", "AgenticGIS — Settings"))
        # Sizes follow the font scale (fixed pixels clipped the content at 150-200%), capped to
        # the screen; a page that still does not fit scrolls horizontally.
        screen = QApplication.primaryScreen()
        room = screen.availableGeometry().size() if screen else QSize(fs(820), fs(680))
        self.setMinimumSize(min(fs(720), room.width() - 40), min(fs(560), room.height() - 80))
        self.resize(min(fs(820), room.width() - 40), min(fs(680), room.height() - 80))
        self.setObjectName("AgenticGisSettings")
        self.setStyleSheet(_DIALOG_SS)
        self._build_ui()
        self._load()

    # ── build ─────────────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ─ left rail ─
        rail = QFrame()
        rail.setObjectName("SettingsRail")
        rail.setFixedWidth(fs(184))
        rail.setStyleSheet(
            _PANE_SS
            + f"QFrame#SettingsRail {{ background: {_SURFACE_2}; border: none;"
            f" border-right: 1px solid {_BORDER_SOFT}; }}"
        )
        rail_col = QVBoxLayout(rail)
        rail_col.setContentsMargins(10, 16, 10, 12)
        rail_col.setSpacing(6)
        brand = _lbl("AgenticGIS", color=_TEXT, size=13)
        brand.setFont(_mono(13, QFont.Weight.DemiBold))
        brand.setContentsMargins(8, 0, 0, 0)
        rail_col.addWidget(brand)
        group_lbl = _lbl(QCoreApplication.translate("SettingsDialog", "Settings"), color=_TEXT_4, size=11)
        group_lbl.setContentsMargins(8, 8, 0, 0)
        rail_col.addWidget(group_lbl)
        self._rail = QListWidget()
        self._rail.setFont(_mono(13))
        self._rail.setStyleSheet(_RAIL_SS)
        self._rail.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._rail.setAccessibleName(QCoreApplication.translate("SettingsDialog", "Settings"))
        for name in (
            QCoreApplication.translate("SettingsDialog", "Connection"),
            QCoreApplication.translate("SettingsDialog", "Permissions"),
            QCoreApplication.translate("SettingsDialog", "External agents"),
            QCoreApplication.translate("SettingsDialog", "Appearance"),
        ):
            self._rail.addItem(name)
        rail_col.addWidget(self._rail, 1)
        version = _plugin_version()
        if version:
            ver = _lbl(f"v{version}", color=_TEXT_4, size=11)
            ver.setContentsMargins(8, 0, 0, 0)
            rail_col.addWidget(ver)
        root.addWidget(rail)

        # ─ content column ─
        content = QWidget()
        content.setStyleSheet(_PANE_SS)
        col = QVBoxLayout(content)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)

        crumb_bar = QFrame()
        crumb_bar.setObjectName("SettingsCrumb")
        crumb_bar.setFixedHeight(max(42, fs(13) + 26))
        crumb_bar.setStyleSheet(
            f"QFrame#SettingsCrumb {{ background: transparent; border: none;"
            f" border-bottom: 1px solid {_BORDER_SOFT}; }}"
        )
        crumb_row = QHBoxLayout(crumb_bar)
        crumb_row.setContentsMargins(24, 0, 24, 0)
        self._crumb = QLabel()
        self._crumb.setFont(_mono(13))
        self._crumb.setStyleSheet("background: transparent;")
        crumb_row.addWidget(self._crumb)
        col.addWidget(crumb_bar)

        self._pages = QStackedWidget()
        self._pages.setStyleSheet("QStackedWidget { background: transparent; }")
        self._pages.addWidget(self._page(self._connection_page()))
        self._pages.addWidget(self._page(self._permissions_section()))
        self._pages.addWidget(self._page(self._mcp_section()))
        self._pages.addWidget(self._page(self._appearance_section()))
        col.addWidget(self._pages, 1)

        # ─ footer ─
        footer = QFrame()
        footer.setObjectName("SettingsFooter")
        footer.setStyleSheet(
            f"QFrame#SettingsFooter {{ background: transparent; border: none;"
            f" border-top: 1px solid {_BORDER_SOFT}; }}"
        )
        btn_row = QHBoxLayout(footer)
        btn_row.setContentsMargins(24, 12, 24, 12)
        btn_row.setSpacing(8)
        note = _lbl(
            QCoreApplication.translate(
                "SettingsDialog", "Runs entirely on QGIS's bundled Python — nothing to install."
            ),
            color=_TEXT_4,
            size=11,
        )
        note.setWordWrap(True)   # was cut mid-letter when the buttons left it too little room
        btn_row.addWidget(note, 1)

        self._cancel_btn = QPushButton(QCoreApplication.translate("SettingsDialog", "Cancel"))
        self._cancel_btn.setFont(_mono(12))
        self._cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_btn.setStyleSheet(_BTN_SECONDARY_SS)
        self._cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self._cancel_btn)

        self._save_btn = QPushButton(QCoreApplication.translate("SettingsDialog", "Save"))
        self._save_btn.setFont(_mono(12, QFont.Weight.DemiBold))
        self._save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._save_btn.setStyleSheet(_BTN_PRIMARY_SS)
        self._save_btn.setDefault(True)
        self._save_btn.clicked.connect(self._save_and_accept)
        btn_row.addWidget(self._save_btn)
        col.addWidget(footer)
        root.addWidget(content, 1)

        self._rail.currentRowChanged.connect(self._show_page)
        self._rail.setCurrentRow(0)

    def _page(self, body):
        """Wrap a page body in a scroll area with comfortable margins."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        holder = QWidget()
        # ".QWidget": only plain containers. A selector-less sheet here also reached every
        # tooltip raised below it and made its background transparent (light text on white).
        holder.setStyleSheet(".QWidget { background: transparent; }")
        v = QVBoxLayout(holder)
        v.setContentsMargins(24, 20, 24, 24)
        v.setSpacing(0)
        v.addWidget(body)
        v.addStretch(1)
        scroll.setWidget(holder)
        scroll.viewport().setStyleSheet(".QWidget { background: transparent; }")
        return scroll

    def _show_page(self, index):
        if index < 0:
            return
        self._pages.setCurrentIndex(index)
        section = escape(QCoreApplication.translate("SettingsDialog", "Settings"))
        page = escape(self._rail.item(index).text())
        self._crumb.setText(
            f"<span style='color:{_TEXT_3};'>{section}</span>"
            f"<span style='color:{_TEXT_4};'>&nbsp;&nbsp;›&nbsp;&nbsp;</span>"
            f"<span style='color:{_TEXT};'>{page}</span>"
        )

    def _connection_page(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        v.addWidget(
            _group_header(
                QCoreApplication.translate("SettingsDialog", "Connection"),
                QCoreApplication.translate(
                    "SettingsDialog",
                    "How AgenticGIS reaches a model. Configure any mode; the one marked "
                    "“Active” is used for chat after you Save."
                ),
            )
        )

        track = QFrame()
        track.setObjectName("SegmentTrack")
        track.setStyleSheet(
            f"QFrame#SegmentTrack {{ background: {_SURFACE_2}; border: 1px solid {_BORDER_SOFT};"
            f" border-radius: 8px; }}"
        )
        track_row = QHBoxLayout(track)
        track_row.setContentsMargins(2, 2, 2, 2)
        self.connection_tabs = QTabBar()
        self.connection_tabs.setFont(_mono(12, QFont.Weight.Medium))
        self.connection_tabs.setStyleSheet(_TAB_SS)
        self.connection_tabs.setDrawBase(False)
        self.connection_tabs.setExpanding(False)
        self.connection_tabs.setUsesScrollButtons(False)
        self.connection_tabs.setIconSize(QSize(fs(8), fs(8)))   # the "active" dot
        self.connection_tabs.setAccessibleName(QCoreApplication.translate("SettingsDialog", "Connection"))
        self._mode_names = (
            QCoreApplication.translate("SettingsDialog", "API key"),
            QCoreApplication.translate("SettingsDialog", "Custom endpoint"),
            QCoreApplication.translate("SettingsDialog", "CLI agent"),
        )
        for label in self._mode_names:
            self.connection_tabs.addTab(label)
        self.connection_tabs.currentChanged.connect(self.stack_set)
        track_row.addWidget(self.connection_tabs)
        v.addWidget(track, 0, Qt.AlignmentFlag.AlignLeft)

        # Only the active panel is visible, so the page is exactly as tall as
        # it (a QStackedWidget is as tall as its tallest panel).
        self._mode_panels = [self._api_key_panel(), self._custom_panel(), self._cli_agent_panel()]
        for panel in self._mode_panels:
            v.addWidget(panel)
        return page

    # ── external agents (MCP) ────────────────────────────────────────────────
    def _mcp_section(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        v.addWidget(
            _group_header(
                QCoreApplication.translate("SettingsDialog", "External agents"),
                QCoreApplication.translate(
                    "SettingsDialog", "Let agent CLIs outside QGIS drive this session through a local MCP server."
                ),
            )
        )
        card = _Card()
        self.mcp_enabled_check = _Toggle()
        self.mcp_enabled_check.setChecked(bool(self.config.get("mcp_enabled")))
        card.add_row(
            QCoreApplication.translate("SettingsDialog", "Expose QGIS tools over MCP"),
            QCoreApplication.translate(
                "SettingsDialog",
                "Lets command-line agents such as Claude Code, Codex or OpenCode work in this QGIS session. "
                "The README section \"External agent access (MCP)\" has the setup steps for each one. "
                "Only programs on this computer can connect. Applied when you press Save."
            ),
            self.mcp_enabled_check,
        )
        v.addWidget(card)
        return page

    # ── permissions ──────────────────────────────────────────────────────────
    def _permissions_section(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        v.addWidget(_group_header(
            QCoreApplication.translate("SettingsDialog", "Permissions"),
            QCoreApplication.translate("SettingsDialog", "What the assistant may do without asking you first."),
        ))
        card = _Card()
        self.external_access_check = _Toggle()
        self.external_access_check.setChecked(bool(self.config.get("external_access_always_allowed")))
        card.add_row(
            QCoreApplication.translate("SettingsDialog", "Always allow external access"),
            QCoreApplication.translate(
                "SettingsDialog",
                "When on, the assistant no longer asks before it uses files, folders, databases or web "
                "addresses outside your loaded layers, runs code that reaches them, or uses Earth Engine. "
                "This applies to every chat. Turn it off to be asked each time again."
            ),
            self.external_access_check,
        )
        v.addWidget(card)
        return page

    # ── appearance ───────────────────────────────────────────────────────────
    def _appearance_section(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        v.addWidget(
            _group_header(
                QCoreApplication.translate("SettingsDialog", "Appearance"),
                QCoreApplication.translate("SettingsDialog", "Text size in the chat dock and this dialog."),
            )
        )
        card = _Card()
        self.font_scale_combo = _cmb(_Combo())
        self.font_scale_combo.setMinimumWidth(fs(110))
        saved = clamp_font_scale(self.config.get("font_scale"))
        scales = sorted({0.75, 0.9, 1.0, 1.15, 1.25, 1.5, 1.75, 2.0, saved})
        for scale in scales:
            self.font_scale_combo.addItem(f"{round(scale * 100)}%", scale)
        self.font_scale_combo.setCurrentIndex(scales.index(saved))
        card.add_row(
            QCoreApplication.translate("SettingsDialog", "Font size"),
            QCoreApplication.translate(
                "SettingsDialog",
                "Follows the QGIS font size (Settings → Options → General) and scales on top of it. "
                "The chat dock is resized when you save; during a running turn, when that turn ends."
            ),
            self.font_scale_combo,
        )
        v.addWidget(card)
        return page

    # ── stack panels ──────────────────────────────────────────────────────────
    def stack_set(self, index):
        for i, panel in enumerate(self._mode_panels):
            panel.setVisible(i == index)
        self._update_connection_tab_labels()
        if (index == 2 and getattr(self, "_loaded", False)
                and not getattr(self, "_cli_scan_performed", False)):
            self._scan_cli_agents()

    def _current_mode(self):
        return getattr(self, "_pending_connection_mode", self.config.get("connection_mode"))

    def _set_active_connection_mode(self, mode):
        if mode == config_mod.MODE_SUBSCRIPTION:
            mode = config_mod.MODE_CLI_TOOL
        self._pending_connection_mode = mode
        # Refresh the CLI agent list so the "· active" marker (and the
        # active-first reorder) reflects the new mode. In API key or
        # Custom mode no CLI is in use, so the marker is removed.
        if hasattr(self, "_cli_scan_rows") and hasattr(self, "cli_agent_list"):
            if self.cli_agent_list.count():
                selected = self._selected_cli_agent_id()
            else:
                selected = self.config.get("cli_tool") or "claude"
            self._fill_cli_agent_list(
                selected, scanned=self._cli_scan_performed
            )
        self._update_connection_tab_labels()

    def _active_connection_index(self):
        mode = self._current_mode()
        if mode == config_mod.MODE_SUBSCRIPTION:
            mode = config_mod.MODE_CLI_TOOL
        return next((i for i, value in enumerate(_MODE_IDS) if value == mode), 0)

    def _update_connection_tab_labels(self):
        if not hasattr(self, "connection_tabs"):
            return

        active_index = self._active_connection_index()

        def active_label(index, text):
            if index == active_index:
                return QCoreApplication.translate("SettingsDialog", "Active · {mode}").format(mode=text)
            return text

        provider_label = self.provider_combo.currentText() if hasattr(self, "provider_combo") else ""
        api_model = self.model_picker.currentText().strip() if hasattr(self, "model_picker") else ""
        api_base_url = (
            self.api_base_url_edit.text().strip() if hasattr(self, "api_base_url_edit") else ""
        )
        # Active mode: a green dot on its tab, and its "Use" button reads "✓ In use".
        if not hasattr(self, "_active_dot"):
            self._active_dot = _dot_icon(_SUCCESS, fs(8))
        for index in range(self.connection_tabs.count()):
            self.connection_tabs.setTabIcon(index, self._active_dot if index == active_index else QIcon())
        for index, attr in enumerate(("api_use_btn", "custom_use_btn")):
            button = getattr(self, attr, None)
            if button is not None:
                button.setText(
                    "✓ " + QCoreApplication.translate("SettingsDialog", "In use") if index == active_index
                    else QCoreApplication.translate("SettingsDialog", "Use")
                )
                button.setEnabled(index != active_index)

        api_text = self._mode_names[0]
        self.connection_tabs.setTabText(0, active_label(0, api_text))
        self.connection_tabs.setTabToolTip(
            0,
            "\n".join(
                part for part in (active_label(0, api_text), provider_label, api_model, api_base_url)
                if part
            ),
        )

        custom_format = (
            self.custom_format_combo.currentText() if hasattr(self, "custom_format_combo") else ""
        )
        custom_model = (
            self.custom_model_picker.currentText().strip()
            if hasattr(self, "custom_model_picker") else ""
        )
        custom_url = self.custom_url_edit.text().strip() if hasattr(self, "custom_url_edit") else ""
        custom_text = self._mode_names[1]
        self.connection_tabs.setTabText(1, active_label(1, custom_text))
        self.connection_tabs.setTabToolTip(
            1,
            "\n".join(
                part for part in (active_label(1, custom_text), custom_format, custom_model, custom_url)
                if part
            ),
        )

        agent_label = self.cli_agent_name.text() if hasattr(self, "cli_agent_name") else ""
        cli_model = (
            self.cli_model_picker.currentText().strip()
            if hasattr(self, "cli_model_picker") else ""
        )
        cli_path = self.cli_path_edit.text().strip() if hasattr(self, "cli_path_edit") else ""
        cli_text = self._mode_names[2]
        self.connection_tabs.setTabText(2, active_label(2, cli_text))
        self.connection_tabs.setTabToolTip(
            2,
            "\n".join(part for part in (active_label(2, cli_text), agent_label, cli_model, cli_path) if part),
        )

    def _model_group(self, card, picker_attr):
        """Card row holding the model picker (always shown: a name can be typed without a test)."""
        picker = _ModelPickerWidget()
        picker.setMinimumWidth(fs(240))
        picker.modelChanged.connect(self._update_connection_tab_labels)
        setattr(self, picker_attr, picker)
        row = card.add_row(
            QCoreApplication.translate("SettingsDialog", "Model"),
            QCoreApplication.translate("SettingsDialog", "Pick from the list or type a custom name, then press Enter."),
            picker,
        )
        picker._btn.setAccessibleName(QCoreApplication.translate("SettingsDialog", "Model"))
        return row

    def _test_row(self, card, btn_attr, status_attr, mode, use_btn_attr=None):
        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        btn = _ghost_btn(QCoreApplication.translate("SettingsDialog", "Test connection"))
        btn.clicked.connect(lambda: self._test_connection(mode))
        setattr(self, btn_attr, btn)
        buttons.addWidget(btn)
        if use_btn_attr:
            use_btn = _ghost_btn(QCoreApplication.translate("SettingsDialog", "Use"))
            use_btn.clicked.connect(lambda _checked=False, m=mode: self._use_connection_mode(m))
            setattr(self, use_btn_attr, use_btn)
            buttons.addWidget(use_btn)
        status = _lbl(QCoreApplication.translate("SettingsDialog", "Not tested yet"), color=_TEXT_3)
        status.setWordWrap(True)
        setattr(self, status_attr, status)
        card.add_row(QCoreApplication.translate("SettingsDialog", "Connection"), status, buttons)

    @staticmethod
    def _panel_column():
        w = QWidget()
        w.setStyleSheet(".QWidget { background: transparent; }")   # see _page
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(12)
        return w, col

    def _api_key_panel(self):
        w, col = self._panel_column()
        card = _Card()

        self.provider_combo = _cmb(_Combo())
        self.provider_combo.setMinimumWidth(fs(220))
        for p in providers.all_providers():
            self.provider_combo.addItem(p["label"], p["id"])
        card.add_row(
            QCoreApplication.translate("SettingsDialog", "Provider"),
            QCoreApplication.translate("SettingsDialog", "Built-in API provider."),
            self.provider_combo,
        )

        self.api_base_url_edit = _inp(QLineEdit())
        self.api_base_url_edit.setMinimumWidth(fs(260))
        self.api_base_url_edit.setPlaceholderText(QCoreApplication.translate("SettingsDialog", "Provider API base URL"))
        self.api_base_url_edit.textChanged.connect(self._update_connection_tab_labels)
        card.add_row(
            QCoreApplication.translate("SettingsDialog", "Base URL"),
            QCoreApplication.translate("SettingsDialog", "Leave the default unless you use a proxy."),
            self.api_base_url_edit,
        )

        api_key_row, self.api_key_edit, self.api_key_eye = _key_field()
        self.api_key_edit.setPlaceholderText(QCoreApplication.translate("SettingsDialog", "Paste your API key here"))
        # Remember which provider the key was typed for; see _on_provider_changed.
        self.api_key_edit.textEdited.connect(
            lambda _text: setattr(self, "_api_key_provider", self.provider_combo.currentData())
        )
        self.api_key_hint = _lbl(
            QCoreApplication.translate("SettingsDialog", "Stored in your QGIS settings on this machine."),
            color=_TEXT_3,
        )
        card.add_row(QCoreApplication.translate("SettingsDialog", "API key"), self.api_key_hint, api_key_row)

        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        self._test_row(card, "api_test_btn", "api_status", config_mod.MODE_API_KEY, use_btn_attr="api_use_btn")
        self.api_model_group = self._model_group(card, "model_picker")
        col.addWidget(card)
        return w

    def _custom_panel(self):
        w, col = self._panel_column()
        card = _Card()

        self.custom_url_edit = _inp(QLineEdit())
        self.custom_url_edit.setMinimumWidth(fs(260))
        self.custom_url_edit.setPlaceholderText("https://api.example.com")
        self.custom_url_edit.textChanged.connect(self._update_connection_tab_labels)
        card.add_row(
            QCoreApplication.translate("SettingsDialog", "Base URL"),
            QCoreApplication.translate("SettingsDialog", "Any OpenAI- or Anthropic-compatible server."),
            self.custom_url_edit,
        )

        custom_key_row, self.custom_key_edit, self.custom_key_eye = _key_field()
        self.custom_key_edit.setPlaceholderText(
            QCoreApplication.translate("SettingsDialog", "API key for this endpoint")
        )
        card.add_row(
            QCoreApplication.translate("SettingsDialog", "API key"),
            QCoreApplication.translate("SettingsDialog", "Optional for local servers."),
            custom_key_row,
        )

        self.custom_format_combo = _cmb(_Combo())
        self.custom_format_combo.setMinimumWidth(fs(220))
        format_labels = (
            QCoreApplication.translate("SettingsDialog", "OpenAI-compatible"),
            QCoreApplication.translate("SettingsDialog", "Anthropic-compatible"),
        )
        for label, value in zip(format_labels, _FORMAT_IDS):
            self.custom_format_combo.addItem(label, value)
        self.custom_format_combo.currentIndexChanged.connect(self._update_connection_tab_labels)
        self.custom_format_combo.currentIndexChanged.connect(
            lambda _i: self._reset_model_group(config_mod.MODE_CUSTOM)
        )
        card.add_row(
            QCoreApplication.translate("SettingsDialog", "API format"),
            QCoreApplication.translate(
                "SettingsDialog", "Which style of API the server offers. Most local servers are OpenAI-compatible."
            ),
            self.custom_format_combo,
        )

        self._test_row(
            card, "custom_test_btn", "custom_status", config_mod.MODE_CUSTOM, use_btn_attr="custom_use_btn",
        )
        self.custom_model_group = self._model_group(card, "custom_model_picker")
        col.addWidget(card)
        return w

    def _cli_agent_panel(self):
        w, col = self._panel_column()
        col.setSpacing(8)
        self._cli_auth_state = None     # None until checked; see _apply_cli_auth
        self._cli_detail_agent = None

        card = _Card()
        col.addWidget(card)

        # Agents: icon tiles. Picking one checks sign-in and loads its models.
        self.cli_scan_btn = _ghost_btn("↻")
        self.cli_scan_btn.setToolTip(QCoreApplication.translate("SettingsDialog", "Rescan for installed agent CLIs"))
        self.cli_scan_btn.setAccessibleName(self.cli_scan_btn.toolTip())
        self.cli_scan_btn.clicked.connect(self._scan_cli_agents)
        self.cli_rescan_btn = self.cli_scan_btn   # one button; old name kept for _run_busy lists
        self.cli_scan_status = _lbl("", color=_TEXT_3)
        card.add_row(QCoreApplication.translate("SettingsDialog", "Agent"), self.cli_scan_status, self.cli_scan_btn)
        self.cli_agent_list = _TileList()
        self.cli_agent_list.setFont(_mono(11))
        self.cli_agent_list.setStyleSheet(_AGENT_TILES_SS)
        self.cli_agent_list.setAccessibleName(QCoreApplication.translate("SettingsDialog", "Agent"))
        self.cli_agent_list.currentItemChanged.connect(self._on_cli_agent_selected)
        card.add_widget(self.cli_agent_list, margins=(8, 2, 8, 2))

        # Status: who, sign-in result, re-check, use.
        self.cli_agent_name = _lbl(
            QCoreApplication.translate("SettingsDialog", "Select an agent"), color=_TEXT, size=13
        )
        self.cli_auth_status = _lbl(QCoreApplication.translate("SettingsDialog", "Not checked yet"), color=_TEXT_3)
        self.cli_auth_status.setWordWrap(True)
        self.cli_auth_btn = _ghost_btn("↻")
        self.cli_auth_btn.setToolTip(
            QCoreApplication.translate("SettingsDialog", "Check sign-in again and reload models")
        )
        self.cli_auth_btn.setAccessibleName(self.cli_auth_btn.toolTip())
        self.cli_auth_btn.clicked.connect(self._check_cli_auth)
        self.cli_use_btn = QPushButton(QCoreApplication.translate("SettingsDialog", "Use"))
        self.cli_use_btn.setFont(_mono(12, QFont.Weight.DemiBold))
        self.cli_use_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cli_use_btn.setStyleSheet(_BTN_PRIMARY_SS)
        self.cli_use_btn.clicked.connect(self._use_cli_agent)
        controls = QHBoxLayout()
        controls.setSpacing(6)
        controls.addWidget(self.cli_auth_btn)
        controls.addWidget(self.cli_use_btn)
        card.add_row(self.cli_agent_name, self.cli_auth_status, controls)
        self.cli_agent_warning = _lbl("", color=_WARN)
        self.cli_agent_warning.setWordWrap(True)
        # The whole row is hidden when there is no warning (a hidden label left an empty strip).
        self._cli_warning_row = card.add_widget(self.cli_agent_warning, margins=(16, 0, 16, 10))
        self._cli_warning_row.setVisible(False)

        self.cli_model_group = self._model_group(card, "cli_model_picker")
        self.cli_model_picker.modelChanged.connect(self._refresh_cli_steps)

        # ─ advanced: binary path + smoke test ─
        # The chevron is a painted icon: a "›" / "⌄" text glyph comes from a fallback font and
        # does not sit on the text's centre line.
        self._cli_adv_btn = QPushButton(QCoreApplication.translate("SettingsDialog", "Advanced"))
        self._cli_adv_btn.setFlat(True)
        self._cli_adv_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cli_adv_btn.setFont(_mono(12))
        self._cli_adv_btn.setIcon(chevron_icon(_TEXT_3, fs(10), "right"))
        self._cli_adv_btn.setIconSize(QSize(fs(10) + 4, fs(10)))
        self._cli_adv_btn.setLayoutDirection(Qt.LayoutDirection.RightToLeft)   # icon after the text
        self._cli_adv_btn.setStyleSheet(
            f"QPushButton {{ color: {_TEXT_3}; background: transparent; border: none;"
            f" padding: 6px 2px; text-align: left; outline: none; }}"
            f"QPushButton:hover, QPushButton:focus {{ color: {_TEXT}; }}"
        )
        # AlignAbsolute: the button's own right-to-left direction would otherwise mirror AlignLeft.
        col.addWidget(self._cli_adv_btn, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignAbsolute)
        adv = _Card()
        adv.setVisible(False)
        self._cli_adv_btn.clicked.connect(lambda: (
            adv.setVisible(not adv.isVisible()),
            self._cli_adv_btn.setIcon(chevron_icon(_TEXT_3, fs(10), "down" if adv.isVisible() else "right")),
        ))
        path_row = QHBoxLayout()
        path_row.setSpacing(6)
        self._cli_path_is_override = False
        self._syncing_cli_path = False
        self._syncing_cli_selection = False
        self.cli_path_edit = _inp(QLineEdit())
        self.cli_path_edit.setMinimumWidth(fs(220))
        self.cli_path_edit.setPlaceholderText(
            QCoreApplication.translate("SettingsDialog", "Auto-detect on PATH (leave empty)")
        )
        self.cli_path_edit.editingFinished.connect(self._scan_cli_agents)
        self.cli_path_edit.textEdited.connect(self._mark_cli_path_override)
        self.cli_path_edit.textChanged.connect(self._update_connection_tab_labels)
        path_row.addWidget(self.cli_path_edit, 1)
        browse_cli = _ghost_btn(QCoreApplication.translate("SettingsDialog", "Browse…"))
        browse_cli.clicked.connect(self._browse_cli)
        path_row.addWidget(browse_cli)
        self.cli_resolved_path = _lbl("", color=_TEXT_3, size=11)
        self.cli_resolved_path.setWordWrap(True)
        self.cli_resolved_path.setVisible(False)
        adv.add_row(
            QCoreApplication.translate("SettingsDialog", "Command path"),
            self.cli_resolved_path,
            path_row,
            stretch_control=True,
        )
        self.cli_test_status = _lbl(
            QCoreApplication.translate("SettingsDialog", "Runs the CLI's version check."), color=_TEXT_3
        )
        self.cli_test_status.setWordWrap(True)
        self.cli_test_btn = _ghost_btn(QCoreApplication.translate("SettingsDialog", "Test binary"))
        self.cli_test_btn.clicked.connect(self._test_cli_agent)
        adv.add_row(QCoreApplication.translate("SettingsDialog", "Binary"), self.cli_test_status, self.cli_test_btn)
        col.addWidget(adv)

        self.sub_status = _lbl(
            QCoreApplication.translate(
                "SettingsDialog", "Delegates to the selected local CLI. AgenticGIS never reads OAuth tokens."
            ),
            color=_TEXT_4,
            size=11,
        )
        self.sub_status.setContentsMargins(4, 0, 0, 0)
        col.addWidget(self.sub_status)
        return w

    def _cli_agent_ready(self):
        row = self._cli_scan_row(self._selected_cli_agent_id())
        has_path = bool(self.cli_path_edit.text().strip())
        return bool(row and row.get("installed")) or has_path

    def _refresh_cli_steps(self, *_args):
        """Sync the Use button and the in-use ring with the current selection."""
        if not hasattr(self, "cli_use_btn"):
            return
        in_use = (
            self._current_mode() == config_mod.MODE_CLI_TOOL
            and self._selected_cli_agent_id() == getattr(self, "_cli_used_agent", None)
        )
        self.cli_use_btn.setText(
            "✓ " + QCoreApplication.translate("SettingsDialog", "In use") if in_use
            else QCoreApplication.translate("SettingsDialog", "Use")
        )
        self.cli_use_btn.setEnabled(self._cli_agent_ready() and not in_use)
        self._paint_cli_agent_icons()

    def _paint_cli_agent_icons(self):
        used = getattr(self, "_cli_used_agent", None) if self._current_mode() == config_mod.MODE_CLI_TOOL else None
        for i in range(self.cli_agent_list.count()):
            item = self.cli_agent_list.item(i)
            agent_id = item.data(Qt.ItemDataRole.UserRole)
            row = self._cli_scan_row(agent_id) or {}
            item.setIcon(_agent_icon(agent_id, row.get("label", agent_id), agent_id == used,
                                     bool(row.get("installed")), size=fs(36)))

    # ── slots ─────────────────────────────────────────────────────────────────
    def _mode_problem(self, mode):
        """``(title, sentence)`` saying why ``mode`` cannot be used for chat yet, or None.

        One rule for "Use" (shown next to the fields) and for Save (shown for the active mode).
        """
        if mode == config_mod.MODE_API_KEY:
            p = providers.get_provider(self.provider_combo.currentData()) or {}
            # The backends fall back to the provider's environment variable, so that counts.
            has_key = self.api_key_edit.text().strip() or os.environ.get(p.get("key_env") or "", "")
            if p.get("id") != "ollama" and not has_key:
                return (QCoreApplication.translate("SettingsDialog", "API key required"),
                        QCoreApplication.translate("SettingsDialog", "Enter an API key first."))
        elif mode == config_mod.MODE_CUSTOM:
            if not self.custom_url_edit.text().strip():
                return (QCoreApplication.translate("SettingsDialog", "Base URL required"),
                        QCoreApplication.translate("SettingsDialog", "Enter a base URL first."))
            if not self.custom_model_picker.currentText().strip():
                return (QCoreApplication.translate("SettingsDialog", "Model required"),
                        QCoreApplication.translate("SettingsDialog", "Choose or type a model first."))
        return None

    def _use_connection_mode(self, mode):
        problem = self._mode_problem(mode)
        if problem:
            self._set_status(self._panel_widgets(mode)[0], problem[1], _DANGER)
            return
        self._set_active_connection_mode(mode)
        if mode == config_mod.MODE_API_KEY:
            self._set_status(
                self.api_status, QCoreApplication.translate("SettingsDialog", "Using API key connection"), _SUCCESS
            )
        elif mode == config_mod.MODE_CUSTOM:
            self._set_status(
                self.custom_status, QCoreApplication.translate("SettingsDialog", "Using custom endpoint"), _SUCCESS
            )

    def _update_key_placeholder(self):
        """Key hints for the chosen provider. The environment-variable alternative goes under
        the label: as a placeholder it was cut off by the field ("…OPENAI_API_KE…")."""
        p = providers.get_provider(self.provider_combo.currentData()) or {}
        env = p.get("key_env", "")
        hint = QCoreApplication.translate("SettingsDialog", "Stored in your QGIS settings on this machine.")
        if env:
            hint += " " + QCoreApplication.translate(
                "SettingsDialog", "Or leave it empty and set {variable}."
            ).format(variable=env)
        self.api_key_hint.setText(hint)
        self.api_key_edit.setPlaceholderText(
            QCoreApplication.translate("SettingsDialog", "No key needed") if p.get("id") == "ollama"
            else QCoreApplication.translate("SettingsDialog", "Paste your API key here")
        )

    def _on_provider_changed(self, index):
        pid = self.provider_combo.itemData(index)
        p = providers.get_provider(pid)
        if p:
            self.model_picker.setCurrentText(p["default_model"])
            self.api_base_url_edit.setText(p["base_url"])
        self._update_key_placeholder()
        # Changing provider invalidates any prior successful test.
        self._reset_model_group(config_mod.MODE_API_KEY)
        # The key in the field stays (never cleared silently), but say whose it is before it
        # can be tested against, or saved for, a different vendor.
        owner = providers.get_provider(getattr(self, "_api_key_provider", pid))
        if p and owner and owner["id"] != pid and self.api_key_edit.text().strip():
            self._set_status(
                self.api_status,
                QCoreApplication.translate(
                    "SettingsDialog", "The key in the field was entered for {old}. Replace it with your {new} key."
                ).format(old=owner["label"], new=p["label"]),
                _WARN,
            )
        self._update_connection_tab_labels()

    # ── connection test / model discovery ───────────────────────────────────────
    def _panel_widgets(self, mode):
        """Return (status_label, test_btn, model_picker, model_group) for a mode."""
        if mode == config_mod.MODE_CUSTOM:
            return (self.custom_status, self.custom_test_btn,
                    self.custom_model_picker, self.custom_model_group)
        if mode == config_mod.MODE_CLI_TOOL:
            return (self.cli_auth_status, self.cli_auth_btn,
                    self.cli_model_picker, self.cli_model_group)
        return (self.api_status, self.api_test_btn,
                self.model_picker, self.api_model_group)

    @staticmethod
    def _set_status(label, text, color):
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setText(text)
        label.setStyleSheet(_label_ss(color))

    def _reset_model_group(self, mode):
        """Forget the last test result. The model row stays, so a name can still be typed."""
        status, _btn, _combo, _group = self._panel_widgets(mode)
        self._set_status(status, QCoreApplication.translate("SettingsDialog", "Not tested yet"), _TEXT_3)

    def _fill_models(self, picker, models):
        """Push a fresh model list into the picker, keeping the current selection."""
        picker.setModels(models, keep_current=True)

    def _connection_params(self, mode):
        """Resolve (wire_format, base_url, api_key) for the given mode's form."""
        if mode == config_mod.MODE_CUSTOM:
            fmt = self.custom_format_combo.currentData() or "openai"
            base_url = self.custom_url_edit.text().strip()
            key = self.custom_key_edit.text().strip()
            return fmt, base_url, key
        pid = self.provider_combo.currentData()
        p = providers.get_provider(pid) or {}
        fmt = p.get("format", "openai")
        base_url = self.api_base_url_edit.text().strip() or p.get("base_url", "")
        key = self.api_key_edit.text().strip()
        if not key and p.get("key_env"):
            import os
            key = os.environ.get(p["key_env"], "")
        return fmt, base_url, key

    def _test_connection(self, mode):
        status, btn, _combo, _group = self._panel_widgets(mode)
        fmt, base_url, key = self._connection_params(mode)

        if mode == config_mod.MODE_CUSTOM and not base_url:
            self._set_status(status, QCoreApplication.translate("SettingsDialog", "Enter a base URL first."), _DANGER)
            return

        def fetch(fmt=fmt, base_url=base_url, key=key):
            if fmt == "anthropic":
                from ..backends.anthropic_http import AnthropicHttpClient
                client = AnthropicHttpClient(
                    api_key=key or None, base_url=base_url or None
                )
            else:
                from ..backends.openai_http import OpenAIHttpClient
                client = OpenAIHttpClient(
                    api_key=key or None, base_url=base_url or None
                )
            return client.list_models()

        def done(result, err, m=mode):
            models, fetch_err = result if result else ([], "")
            self._on_models_fetched(m, list(models or []), err or fetch_err or "")

        self._run_busy(fetch, done, status, QCoreApplication.translate("SettingsDialog", "Checking connection…"), [btn])

    def _on_models_fetched(self, mode, models, err):
        status, _btn, picker, _group = self._panel_widgets(mode)

        if err:
            self._set_status(status, QCoreApplication.translate("SettingsDialog", "Failed · {error}").format(
                error=_short_error(err)
            ), _DANGER)
            return

        count = len(models)
        if count:
            self._set_status(
                status,
                QCoreApplication.translate("SettingsDialog", "Connected · 1 model available")
                if count == 1 else QCoreApplication.translate(
                    "SettingsDialog", "Connected · {count} models available"
                ).format(count=count),
                _SUCCESS,
            )
            self._fill_models(picker, models)
            if count == 1 and not picker.currentText().strip():
                picker.setCurrentText(models[0])   # the only choice: do not leave the model empty
        else:
            self._set_status(
                status,
                QCoreApplication.translate("SettingsDialog", "Connected · no models listed — type a model name below"),
                _SUCCESS,
            )
        self._update_connection_tab_labels()

    def _browse_cli(self):
        import platform as _platform
        if _platform.system() == "Windows":
            flt = QCoreApplication.translate("SettingsDialog", "Executables (*.exe *.cmd *.bat *.com);;All files (*)")
        else:
            flt = QCoreApplication.translate("SettingsDialog", "All files (*)")
        path, _ = QFileDialog.getOpenFileName(
            self, QCoreApplication.translate("SettingsDialog", "Select agent CLI binary"), "", flt
        )
        if path:
            agent_id = _agent_id_for_binary_path(path)
            if agent_id:
                self._select_cli_agent(agent_id, preserve_path_override=True)
            self._cli_path_is_override = True
            self.cli_path_edit.setText(path)
            self._scan_cli_agents()

    def _mark_cli_path_override(self, _text):
        if getattr(self, "_syncing_cli_path", False):
            return
        self._cli_path_is_override = True

    def _selected_cli_agent_id(self):
        item = self.cli_agent_list.currentItem() if hasattr(self, "cli_agent_list") else None
        if item:
            return item.data(Qt.ItemDataRole.UserRole)
        return self.config.get("cli_tool") or "claude"

    def _cli_path_overrides(self):
        selected = self._selected_cli_agent_id()
        path = self.cli_path_edit.text().strip() if hasattr(self, "cli_path_edit") else ""
        if selected and path and getattr(self, "_cli_path_is_override", False):
            return {selected: path}
        return {}

    def _cli_scan_row(self, agent_id):
        for row in getattr(self, "_cli_scan_rows", []):
            if row.get("id") == agent_id:
                return row
        return None

    def _select_cli_agent(self, agent_id, preserve_path_override=False):
        if preserve_path_override:
            self._syncing_cli_selection = True
        try:
            for i in range(self.cli_agent_list.count()):
                item = self.cli_agent_list.item(i)
                if item.data(Qt.ItemDataRole.UserRole) == agent_id:
                    self.cli_agent_list.setCurrentRow(i)
                    return
            if self.cli_agent_list.count():
                self.cli_agent_list.setCurrentRow(0)
        finally:
            if preserve_path_override:
                self._syncing_cli_selection = False

    def _run_busy(self, fn, on_done, label, text, buttons):
        """Run ``fn`` in the background with a spinner in ``label``.

        ``buttons`` are disabled until it finishes; ``on_done(result, err)``
        then runs on the UI thread.
        """
        for btn in buttons:
            btn.setEnabled(False)
        label.setStyleSheet(_label_ss(_TEXT_3))
        frame = [0]

        def tick():
            label.setText(f"{_SPINNER[frame[0] % len(_SPINNER)]}  {text}")
            frame[0] += 1

        tick()
        timer = QTimer(self)
        timer.timeout.connect(tick)
        timer.start(80)

        task = _BgTask(fn)
        _LIVE_TASKS.add(task)

        def finish(result, err):
            _LIVE_TASKS.discard(task)
            task.deleteLater()
            try:
                timer.stop()
                for btn in buttons:
                    btn.setEnabled(True)
                on_done(result, err)
            except RuntimeError:
                pass  # dialog was closed while the task ran  # nosec B110

        task.done.connect(finish)
        task.start()

    def _scan_cli_agents(self):
        from ..backends.cli_backend import scan_cli_agents

        if getattr(self, "_cli_scanning", False):
            return
        self._cli_scanning = True
        overrides = self._cli_path_overrides()

        def done(rows, err):
            self._cli_scanning = False
            if err:
                self._set_status(
                    self.cli_scan_status,
                    QCoreApplication.translate("SettingsDialog", "Scan failed · {error}").format(
                        error=display_backend_feedback(err)
                    ),
                    _DANGER,
                )
                return
            self._cli_scan_rows = rows
            self._cli_scan_performed = True
            self._fill_cli_agent_list(self._selected_cli_agent_id(), scanned=True)

        self._run_busy(
            lambda: scan_cli_agents(overrides), done, self.cli_scan_status,
            QCoreApplication.translate("SettingsDialog", "Scanning for agent CLIs…"),
            [self.cli_scan_btn, self.cli_rescan_btn, self.cli_test_btn, self.cli_auth_btn],
        )

    def _fill_cli_agent_list(self, selected, scanned):
        self.cli_agent_list.blockSignals(True)
        self.cli_agent_list.clear()
        found = 0
        # The "· active" marker and the active-first reorder only apply
        # when CLI Agent is the active connection mode. In API key or
        # Custom mode no CLI is in use, so no agent should be flagged
        # active or hoisted to the top.
        is_cli_mode = self._current_mode() == config_mod.MODE_CLI_TOOL
        active_id = selected if is_cli_mode else None
        active_row = None
        rest = []
        for row in self._cli_scan_rows:
            if active_row is None and row.get("id") == active_id:
                active_row = row
            else:
                rest.append(row)
        if scanned:
            rest.sort(key=lambda r: not r.get("installed"))
        ordered_rows = ([active_row] if active_row is not None else []) + rest
        for row in ordered_rows:
            found += 1 if row.get("installed") else 0
            if row.get("installed") and (scanned or row.get("_selected_probe")):
                status = QCoreApplication.translate("SettingsDialog", "installed")
            else:
                status = (
                    QCoreApplication.translate("SettingsDialog", "not installed")
                    if scanned
                    else QCoreApplication.translate("SettingsDialog", "not scanned")
                )
            in_use = row.get("id") == active_id
            active = " · " + QCoreApplication.translate("SettingsDialog", "in use") if in_use else ""
            item = QListWidgetItem(row["label"].replace(" CLI", ""))
            item.setData(Qt.ItemDataRole.UserRole, row["id"])
            credentials = display_backend_feedback(row.get("credential_style", ""))
            item.setToolTip(f"{row['label']} · {status}{active}\n{credentials}".strip())
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            # Fill the grid cell: by default the label wraps at the icon's width, and long
            # names were then elided or cut depending on the font scale.
            item.setSizeHint(self.cli_agent_list._tile - QSize(4, 4))
            self.cli_agent_list.addItem(item)
            # Only installed agents get a tile (plus the saved one, so it stays selectable).
            item.setHidden(not row.get("installed") and row.get("id") != selected)
        self.cli_agent_list.blockSignals(False)
        self.cli_agent_list.fit()
        self._select_cli_agent(selected, preserve_path_override=True)
        if scanned:
            missing = len(self._cli_scan_rows) - found
            if found and missing:
                text = QCoreApplication.translate(
                    "SettingsDialog", "{found} installed · {missing} more supported"
                ).format(found=found, missing=missing)
            elif found:
                text = QCoreApplication.translate("SettingsDialog", "{found} installed").format(found=found)
            else:
                text = QCoreApplication.translate(
                    "SettingsDialog", "None found — install an agent CLI, or set its path under Advanced."
                )
            self.cli_scan_status.setText(text)
        else:
            self.cli_scan_status.setText(QCoreApplication.translate("SettingsDialog", "Scanning when this tab opens…"))
        self.cli_scan_status.setStyleSheet(_label_ss(_TEXT_3))
        self._update_cli_agent_detail()

    def _seed_cli_agents(self):
        from ..backends.cli_backend import _resolve_binary

        selected = self.config.get("cli_tool") or "claude"
        self._cli_scan_performed = False
        selected_path = _resolve_binary(
            selected,
            self.config.get("cli_path") or "",
        )
        self._cli_scan_rows = [
            dict(
                agent,
                path=selected_path if agent["id"] == selected and selected_path else "",
                real_path=(
                    os.path.realpath(selected_path)
                    if agent["id"] == selected and selected_path else ""
                ),
                installed=bool(agent["id"] == selected and selected_path),
                _catalog_index=index,
                _selected_probe=agent["id"] == selected,
            )
            for index, agent in enumerate(CLI_AGENT_CATALOG)
        ]
        self._fill_cli_agent_list(selected, scanned=False)

    def _on_cli_agent_selected(self, _current, _previous=None):
        agent_id = self._selected_cli_agent_id()
        used = getattr(self, "_cli_used_agent", None)
        changed = agent_id != self._cli_detail_agent
        if changed:
            # A list rebuild (scan) re-selects the same agent — keep its state.
            if used and self._cli_detail_agent == used:
                # Looking at another tile must not lose the in-use agent's model and path.
                self._cli_used_fields = self._cli_fields()
            self._cli_detail_agent = agent_id
            self._cli_auth_state = None
            self.cli_test_status.setText(QCoreApplication.translate("SettingsDialog", "Runs the CLI's version check."))
            self._set_status(
                self.cli_auth_status, QCoreApplication.translate("SettingsDialog", "Not checked yet"), _TEXT_3
            )
            self.cli_auth_status.setToolTip("")
            self.cli_model_picker.setModels([], keep_current=False)
            self.cli_model_picker.setCurrentText("")
            if self._cli_agent_ready():
                QTimer.singleShot(0, self._check_cli_auth)
        if not getattr(self, "_syncing_cli_selection", False):
            self._cli_path_is_override = False
        if changed and agent_id == used and getattr(self, "_cli_used_fields", None):
            model, path = self._cli_used_fields   # back on the in-use agent: restore them
            self.cli_model_picker.setCurrentText(model)
            if path:
                self._cli_path_is_override = True
                self.cli_path_edit.setText(path)
        self._update_cli_agent_detail()
        self._update_connection_tab_labels()

    def _update_cli_agent_detail(self):
        agent_id = self._selected_cli_agent_id()
        row = self._cli_scan_row(agent_id)
        if not row:
            row = next((dict(agent) for agent in CLI_AGENT_CATALOG if agent["id"] == agent_id), None)
        if not row:
            return

        self.cli_agent_name.setText(row["label"])
        self.cli_agent_name.setToolTip(display_backend_feedback(row.get("credential_style", "")))
        warning = display_backend_feedback(row.get("warning", ""))
        self.cli_agent_warning.setText(warning)
        self._cli_warning_row.setVisible(bool(warning))

        scanned = getattr(self, "_cli_scan_performed", False)
        selected_probe = bool(row.get("_selected_probe"))
        detected = row.get("path", "") if (scanned or selected_probe) else ""
        real_path = row.get("real_path", "")
        self._syncing_cli_path = True
        try:
            if not self._cli_path_is_override:
                self.cli_path_edit.setText(detected)
            self.cli_path_edit.setPlaceholderText(
                QCoreApplication.translate("SettingsDialog", "Auto-detect on PATH (leave empty)")
            )
        finally:
            self._syncing_cli_path = False

        show_resolved = bool(real_path and detected and real_path != detected)
        self.cli_resolved_path.setText(real_path if show_resolved else "")
        self.cli_resolved_path.setVisible(show_resolved)

        installed = bool(row.get("installed")) if (scanned or selected_probe) else False
        has_path = bool(self.cli_path_edit.text().strip())
        self.cli_test_btn.setEnabled(installed or has_path)
        self.cli_auth_btn.setEnabled(installed or has_path)
        # A scanned agent that is gone must not keep reading "Set up previously" / "In use".
        missing = scanned and not installed and not has_path
        if missing:
            self._set_status(
                self.cli_auth_status,
                QCoreApplication.translate(
                    "SettingsDialog", "Not installed — install it, or set its path under Advanced."
                ),
                _DANGER,
            )
        elif getattr(self, "_cli_missing_shown", False):
            self._set_status(
                self.cli_auth_status, QCoreApplication.translate("SettingsDialog", "Not checked yet"), _TEXT_3
            )
        self._cli_missing_shown = missing
        self._refresh_cli_steps()

    def _cli_fields(self):
        """(model, override path) currently shown for the selected agent."""
        path = self.cli_path_edit.text().strip() if self._cli_path_is_override else ""
        return self.cli_model_picker.currentText().strip(), path

    def _selected_cli_backend_factory(self):
        """Return a thread-safe ``make()`` that builds the selected CLI backend.

        Widget state and settings are read here on the UI thread; ``make()``
        only resolves the binary (may spawn processes) and needs no Qt/QGIS.
        """
        from ..backends.cli_backend import _resolve_binary, CliToolBackend

        agent_id = self._selected_cli_agent_id()
        path = self.cli_path_edit.text().strip() if self._cli_path_is_override else ""
        settings = self.config.all()  # plain dict: no QSettings access off-thread

        def make():
            binary = _resolve_binary(agent_id, path)
            if not binary:
                return None
            backend = CliToolBackend(settings, None, None)
            backend.tool = agent_id
            backend.binary = binary
            return backend

        return make

    def _test_cli_agent(self):
        make = self._selected_cli_backend_factory()

        def work():
            backend = make()
            return None if backend is None else backend.test_cli()

        def done(result, err):
            if err:
                ok, detail = False, err
            elif result is None:
                ok, detail = False, QCoreApplication.translate("BackendFeedback", "Binary not found")
            else:
                ok, detail = result
            color = _SUCCESS if ok else _DANGER
            detail = display_backend_feedback(detail)
            if result:
                if ok:
                    text = QCoreApplication.translate("SettingsDialog", "OK · {detail}").format(detail=detail)
                else:
                    text = QCoreApplication.translate("SettingsDialog", "Failed · {detail}").format(detail=detail)
            else:
                text = detail
            self._set_status(self.cli_test_status, text, color)

        self._run_busy(
            work, done, self.cli_test_status, QCoreApplication.translate("SettingsDialog", "Testing…"),
            [self.cli_test_btn, self.cli_auth_btn, self.cli_scan_btn, self.cli_rescan_btn],
        )

    def _check_cli_auth(self):
        make = self._selected_cli_backend_factory()

        def work():
            backend = make()
            if backend is None:
                return None
            state, detail = backend.auth_status()
            try:
                models = backend.list_models()
            except Exception:  # noqa: BLE001 — a model list is optional
                models = []
            return state, detail, models

        def done(result, err):
            if err:
                result = ("unknown", err, [])
            if result is None:
                result = ("missing", QCoreApplication.translate("BackendFeedback", "Binary not found"), [])
            self._apply_cli_auth(*result)

        self._run_busy(
            work, done, self.cli_auth_status, QCoreApplication.translate("SettingsDialog", "Checking sign-in…"),
            [self.cli_auth_btn, self.cli_test_btn, self.cli_scan_btn, self.cli_rescan_btn],
        )

    def _apply_cli_auth(self, state, detail, models):
        self._cli_auth_state = state
        n = len(models)
        detail = str(display_backend_feedback(detail) or "")
        # What the CLI said is not part of the "can't report" text; keep it reachable on hover.
        self.cli_auth_status.setToolTip(detail if state not in ("ready", "login_required", "missing") else "")
        if n == 1:
            loaded = " · " + QCoreApplication.translate("SettingsDialog", "1 model")
        elif n:
            loaded = " · " + QCoreApplication.translate("SettingsDialog", "{count} models").format(count=n)
        else:
            loaded = ""
        if state == "ready":
            self._set_status(
                self.cli_auth_status,
                QCoreApplication.translate("SettingsDialog", "Signed in · {detail}{models}").format(
                    detail=detail, models=loaded
                ),
                _SUCCESS,
            )
        elif state == "login_required":
            self._set_status(
                self.cli_auth_status,
                QCoreApplication.translate(
                    "SettingsDialog", "Not signed in · {detail}. Run the CLI in a terminal to log in, then check again."
                ).format(detail=detail.rstrip(". ")),
                _WARN,
            )
        elif state == "missing":
            self._set_status(self.cli_auth_status, detail, _DANGER)
        else:
            self._set_status(
                self.cli_auth_status,
                QCoreApplication.translate(
                    "SettingsDialog",
                    "This CLI can't report sign-in status — continue if it works in a terminal{models}"
                ).format(models=loaded),
                _TEXT_3,
            )
        saved = self.config.get("cli_model") or ""
        self.cli_model_picker.setActive(saved)
        self._fill_models(self.cli_model_picker, models)
        if not self.cli_model_picker.currentText().strip():
            same_agent = self._selected_cli_agent_id() == (self.config.get("cli_tool") or "")
            if saved and same_agent:
                self.cli_model_picker.setCurrentText(saved)
            elif models:
                self.cli_model_picker.setCurrentText(models[0])
        self._refresh_cli_steps()
        self._update_connection_tab_labels()

    def _use_cli_agent(self):
        self._cli_used_agent = self._selected_cli_agent_id()
        self._cli_used_fields = None
        self._set_active_connection_mode(config_mod.MODE_CLI_TOOL)
        self._refresh_cli_steps()
        self._update_connection_tab_labels()

    # ── load / save ───────────────────────────────────────────────────────────
    def _load(self):
        mode = self.config.get("connection_mode")
        if mode == config_mod.MODE_SUBSCRIPTION:
            mode = config_mod.MODE_CLI_TOOL
        self._pending_connection_mode = mode
        index = next((i for i, m in enumerate(_MODE_IDS) if m == mode), 0)
        self.connection_tabs.setCurrentIndex(index)
        self.stack_set(index)

        pid = self.config.get("provider")
        if mode != config_mod.MODE_API_KEY or not providers.get_provider(pid):
            # Another mode is active, so "provider" / "model" describe that one; the API key
            # tab's own choice is kept under "api_provider" / "api_model".
            pid = self.config.get("api_provider") or pid
        saved_url = self.config.get("api_base_url") or ""
        if not providers.get_provider(pid):
            # Saved by 0.4.6 in Custom mode, which overwrote "provider": recover it from the URL.
            pid = next((item["id"] for item in providers.all_providers() if item["base_url"] == saved_url), "")
        idx = self.provider_combo.findData(pid)
        self.provider_combo.setCurrentIndex(max(0, idx))
        p = providers.get_provider(self.provider_combo.currentData())
        self.api_base_url_edit.setText(saved_url or (p["base_url"] if p else ""))
        self.api_key_edit.setText(self.config.get("api_key") or "")
        self._api_key_provider = self.provider_combo.currentData()
        self._update_key_placeholder()

        self.custom_url_edit.setText(self.config.get("custom_base_url") or "")
        self.custom_key_edit.setText(self.config.get("custom_api_key") or "")
        cfmt = self.config.get("custom_format")
        fidx = next((i for i, v in enumerate(_FORMAT_IDS) if v == cfmt), 0)
        self.custom_format_combo.setCurrentIndex(fidx)

        saved_cli_path = self.config.get("cli_path") or ""
        self._cli_path_is_override = bool(saved_cli_path)
        self._syncing_cli_path = True
        try:
            self.cli_path_edit.setText(saved_cli_path)
        finally:
            self._syncing_cli_path = False
        # The agent Save will store: the saved one until "Use" is pressed on another tile.
        self._cli_used_agent = self.config.get("cli_tool") or "claude"
        self._cli_used_fields = None
        self._seed_cli_agents()
        self._select_cli_agent(self._cli_used_agent)

        # Pre-fill saved models (Test connection refreshes the available list).
        if mode == config_mod.MODE_API_KEY:
            api_model = self.config.get("model") or ""
        else:
            api_model = self.config.get("api_model") or (p["default_model"] if p else "")
        self.model_picker.setCurrentText(api_model)
        self.model_picker.setActive(api_model)   # badge the saved model as active
        if api_model:
            self._set_status(
                self.api_status,
                QCoreApplication.translate("SettingsDialog", "Test connection to refresh the model list."),
                _TEXT_3,
            )

        custom_model = self.config.get("custom_model") or ""
        self.custom_model_picker.setCurrentText(custom_model)
        self.custom_model_picker.setActive(custom_model)
        if custom_model:
            self._set_status(
                self.custom_status,
                QCoreApplication.translate("SettingsDialog", "Test connection to refresh the model list."),
                _TEXT_3,
            )

        cli_model = self.config.get("cli_model") or ""
        self.cli_model_picker.setCurrentText(cli_model)
        self.cli_model_picker.setActive(cli_model)
        if mode == config_mod.MODE_CLI_TOOL:
            # Set up before: unlock the steps; Check sign-in refreshes models.
            self._cli_auth_state = "saved"
            self._set_status(
                self.cli_auth_status,
                QCoreApplication.translate(
                    "SettingsDialog", "Set up previously — check again to refresh the model list."
                ),
                _TEXT_3,
            )
        self._refresh_cli_steps()

        self._update_connection_tab_labels()
        self._loaded = True
        if index == 2:
            QTimer.singleShot(0, self._scan_cli_agents)

    def _save_and_accept(self):
        """Store every tab's fields under its own keys; the mode marked Active is the one chat uses.

        Only the active mode must be complete. A tab that was merely looked at keeps its edits
        (they are saved) but does not become active without "Use".
        """
        mode = self._current_mode()
        problem = self._mode_problem(mode)
        if problem:
            index = self._active_connection_index()
            self._rail.setCurrentRow(0)
            self.connection_tabs.setCurrentIndex(index)   # show the fields the message is about
            QMessageBox.warning(self, problem[0], QCoreApplication.translate(
                "SettingsDialog", "“{mode}” is the active connection. {problem}"
            ).format(mode=self._mode_names[index], problem=problem[1]) + "\n\n" + QCoreApplication.translate(
                "SettingsDialog", "To chat through another connection instead, open its tab and press “Use”."
            ))
            return

        self.config.set("connection_mode", mode)

        # API key tab
        provider_obj = providers.get_provider(self.provider_combo.currentData()) or {}
        api_model = self.model_picker.currentText().strip() or provider_obj.get("default_model", "")
        self.config.set("api_provider", self.provider_combo.currentData())
        self.config.set("api_model", api_model)
        self.config.set("api_key", self.api_key_edit.text().strip())
        self.config.set("api_base_url", self.api_base_url_edit.text().strip())

        # Custom endpoint tab
        custom_model = self.custom_model_picker.currentText().strip()
        self.config.set("custom_base_url", self.custom_url_edit.text().strip())
        self.config.set("custom_api_key", self.custom_key_edit.text().strip())
        self.config.set("custom_format", self.custom_format_combo.currentData())
        self.config.set("custom_model", custom_model)

        # CLI agent tab: the agent in use, never a tile that is only selected. Its model and
        # path come from the form when it is the one shown, else from when it was last shown.
        used = self._cli_used_agent
        if self._selected_cli_agent_id() == used:
            cli_model, cli_path = self._cli_fields()
        elif self._cli_used_fields:
            cli_model, cli_path = self._cli_used_fields
        elif self.config.get("cli_tool") == used:
            cli_model, cli_path = self.config.get("cli_model") or "", self.config.get("cli_path") or ""
        else:
            cli_model, cli_path = "", ""
        self.config.set("cli_tool", used)
        self.config.set("cli_path", cli_path)
        self.config.set("cli_model", cli_model)

        # "provider" and "model" are what the backends read for the active mode.
        if mode == config_mod.MODE_API_KEY:
            self.config.set("provider", self.provider_combo.currentData())
            self.config.set("model", api_model)
        elif mode == config_mod.MODE_CUSTOM:
            self.config.set("provider", "custom")
            self.config.set("model", custom_model)
        elif cli_model:
            self.config.set("model", cli_model)

        self.config.set("external_access_always_allowed", self.external_access_check.isChecked())
        self.config.set(
            "mcp_enabled",
            self.mcp_enabled_check.isChecked(),
        )
        font_scale = self.font_scale_combo.currentData()
        self.config.set("font_scale", font_scale)
        set_font_scale(font_scale)

        self.accept()
