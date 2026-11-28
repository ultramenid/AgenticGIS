"""Popover card that lets the user answer a clarifying question from the agent.

The dock inserts one of these above the input bar when an ``ASK_USER`` event
arrives. Clicking an option button (or submitting the free-text field) emits
the ``submitted`` signal with ``{"choice": str|None, "free_text": str|None}``.

Visual treatment: a larger operational confirmation panel with visible option
descriptions. This prompt is used for permission and clarification moments, so
readability matters more than compactness.
"""

import math

from qgis.PyQt.QtCore import QCoreApplication, QElapsedTimer, QTimer, Qt, QSize, QEvent, pyqtSignal
from qgis.PyQt.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QFont,
    QPainter,
    QPalette,
    QTextDocument,
    QTextOption,
)
from qgis.PyQt.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from .theme import (
    fs,
    ui_font,
    DOCK_SURFACE as _SURFACE,
    DOCK_SURFACE_2 as _SURFACE_2,
    DOCK_CANVAS as _CANVAS,
    DOCK_BORDER as _BORDER,
    DOCK_BORDER_SOFT as _BORDER_SOFT,
    DOCK_TEXT as _TEXT,
    DOCK_TEXT_2 as _TEXT_2,
    DOCK_TEXT_3 as _TEXT_3,
    DOCK_TEXT_4 as _TEXT_4,
    DOCK_ACCENT as _ACCENT,
    DOCK_ACCENT_HOV as _ACCENT_HOV,
    DOCK_BLUE as _BLUE,
    DOCK_WARN as _WARN,
)


def _mono(size, weight=QFont.Weight.Normal):
    """Interface font (historical name — the card used to be monospace)."""
    return ui_font(size + 2, weight)


_USER_FOCUS = (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason, Qt.FocusReason.MouseFocusReason)
_TAB_STOPS = (Qt.FocusPolicy.TabFocus, Qt.FocusPolicy.StrongFocus, Qt.FocusPolicy.WheelFocus)


class _WrapLabel(QLabel):
    """Plain-text label that can also break inside a long token (URL, file path).

    QLabel only wraps at spaces, so one long URL made the whole card wider than
    the dock. ``text()`` is unchanged; only measuring and painting differ.
    """

    def __init__(self, text, color, size, weight=QFont.Weight.Normal, parent=None):
        super().__init__(text, parent)
        self._color = QColor(color)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.setMinimumWidth(0)
        self.setFont(ui_font(size, weight))
        self.setStyleSheet(f"color:{color}; background:transparent; border:none; font-size:{fs(size)}px;")
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def _document(self, width):
        self.ensurePolished()  # the dock measures the card before it is shown; use the final font
        doc = QTextDocument()
        doc.setDocumentMargin(0)
        doc.setDefaultFont(self.font())
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        doc.setDefaultTextOption(option)
        doc.setPlainText(self.text())
        doc.setTextWidth(max(1, width))
        return doc

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return math.ceil(self._document(width).size().height())

    def sizeHint(self):
        width = min(fs(420), math.ceil(self._document(100000).idealWidth()))
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self):
        # Unwrapped height: never more than heightForWidth() gives, or a scroll area holding the
        # label would think it needs a scrollbar for one pixel.
        return QSize(0, self.heightForWidth(100000))

    def paintEvent(self, _event):
        palette = QPalette()
        palette.setColor(QPalette.ColorRole.Text, self._color)
        context = QAbstractTextDocumentLayout.PaintContext()
        context.palette = palette
        doc = self._document(self.width())  # keep a reference: the layout dies with its document
        painter = QPainter(self)
        doc.documentLayout().draw(painter, context)
        painter.end()


class _QuestionBox(QScrollArea):
    """Scrolls a long question on its own so the options below it stay on screen."""

    def __init__(self, content, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setStyleSheet(f"""
            QScrollArea {{ background:transparent; border:none; }}
            QScrollBar:vertical {{ background:transparent; width:6px; margin:0; }}
            QScrollBar::handle:vertical {{ background:{_TEXT_4}; border-radius:3px; min-height:24px; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0; }}
        """)
        self.viewport().setStyleSheet("background:transparent;")
        content.setStyleSheet("background:transparent;")
        self.setWidget(content)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self.widget().heightForWidth(width)

    def sizeHint(self):
        return QSize(self.widget().sizeHint().width(), self.heightForWidth(max(1, self.width())))

    def minimumSizeHint(self):
        return QSize(0, fs(18))


class _OptionRow(QFrame):
    clicked = pyqtSignal(str)

    def __init__(self, label, display_label, description="", parent=None):
        super().__init__(parent)
        self._label = label or ""
        self.setObjectName("AskUserOptionRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.setMinimumHeight(48)
        self._hovered = False
        self._pressed = False
        self._apply_style()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(4)
        layout.addStretch(1)  # with the one below: centre a title-only row in its 48 px

        title = _WrapLabel(display_label, _TEXT, 12, QFont.Weight.DemiBold)
        title.setObjectName("AskUserOptionTitle")
        layout.addWidget(title)
        self.setAccessibleName(display_label)

        if description:
            desc = _WrapLabel(description, _TEXT_2, 11)
            desc.setObjectName("AskUserOptionDescription")
            layout.addWidget(desc)
            self.setAccessibleDescription(description)
        layout.addStretch(1)

    def _card(self):
        parent = self.parent()
        while parent is not None and not isinstance(parent, AskUserCard):
            parent = parent.parent()
        return parent

    def _armed(self):
        card = self._card()
        return card is None or card.is_armed()

    def _apply_style(self):
        bg = _BORDER if self._hovered else _SURFACE_2
        border = _BLUE if self.hasFocus() else _BORDER
        if self._pressed:
            bg = _ACCENT
            border = _ACCENT
        self.setStyleSheet(f"""
            QFrame#AskUserOptionRow {{
                background-color: {bg};
                border: 1px solid {border};
                border-radius: 8px;
            }}
        """)

    def enterEvent(self, event):
        self._hovered = True
        self._apply_style()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._pressed = False
        self._apply_style()
        super().leaveEvent(event)

    def focusInEvent(self, event):
        card = self._card()
        if card is not None and event.reason() not in _USER_FOCUS and not card.is_armed():
            # No answer is pre-selected on a card that just appeared (see AskUserCard.focus_default):
            # focus the user did not move here (set by code, or restored with the window) goes to the card.
            card.focus_default()
            return
        self._apply_style()
        # Bring a row reached by keyboard into view when the card is taller than the dock.
        area = self.parentWidget()
        while area is not None and not isinstance(area, QScrollArea):
            area = area.parentWidget()
        if area is not None:
            area.ensureWidgetVisible(self)
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        self._pressed = False
        self._apply_style()
        super().focusOutEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._armed():
            self._pressed = True
            self._apply_style()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        should_emit = self._pressed and self.rect().contains(event.pos())
        self._pressed = False
        self._apply_style()
        if should_emit:
            self.clicked.emit(self._label)
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            # A key reaches a row through keyboard focus; ignore it while the card is
            # too new to have been read, and ignore a key that is simply held down.
            if not event.isAutoRepeat() and (self._armed() or not self.hasFocus()):
                self.clicked.emit(self._label)
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            self.focusNextPrevChild(event.key() == Qt.Key.Key_Down)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            # Forward Esc to the AskUserCard so it emits the cancelled payload.
            # Walk up the parent chain — self.window() returns the top-level
            # window (QGIS main window), not the AskUserCard, which is a
            # child widget.  This was broken in Qt6 where the card is
            # nested inside a scroll area inside an overlay.
            card = self._card()
            if card is not None:
                card._on_cancel()
                event.accept()
                return
        super().keyPressEvent(event)


class AskUserCard(QFrame):
    submitted = pyqtSignal(object)
    # Clicks and focused key presses are ignored for this long after the card
    # appears: input that was already on its way was not meant for the card.
    ARM_DELAY_MS = 400

    def __init__(self, question, options, allow_free_text=True, parent=None, *, trusted_presentation=False):
        super().__init__(parent)
        self.setObjectName("AskUserCard")
        self.setMaximumWidth(560)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setStyleSheet(f"""
            QFrame#AskUserCard {{
                background-color: {_SURFACE};
                border: 1px solid {_BORDER};
                border-radius: 14px;
            }}
        """)
        self._options = list(options)
        self._trusted_presentation = trusted_presentation
        self._selected_display_label = None
        self._shown = QElapsedTimer()
        # Only the toolkit's own permission prompt marks its options with a role;
        # options written by the agent are normalised and never carry one.
        self._is_permission = trusted_presentation and any(opt.get("role") for opt in self._options)
        details = ""
        if self._is_permission and "\n" in question:
            question, details = question.split("\n", 1)
        self.setAccessibleName(question)  # the card itself takes focus first (focus_default)
        self._first_option_timer = QTimer(self)
        self._first_option_timer.setSingleShot(True)
        self._first_option_timer.timeout.connect(self._focus_first_option)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(12)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(8)

        marker = QLabel("●")
        marker.setStyleSheet(f"color:{_WARN}; background:transparent; border:none; font-size:{fs(10)}px;")
        header_row.addWidget(marker, 0, Qt.AlignmentFlag.AlignVCenter)

        header = QLabel(
            QCoreApplication.translate("AskUserCard", "Permission needed") if self._is_permission
            else QCoreApplication.translate("AskUserCard", "Question from the assistant")
        )
        header.setFont(_mono(10, QFont.Weight.DemiBold))
        header.setStyleSheet(
            f"color:{_TEXT_2}; font-size:{fs(11)}px;"
            f"background:transparent; border:none;"
        )
        # Ignored: a long (translated, scaled) header clips instead of widening the card.
        header.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header_row.addWidget(header, 1)
        outer.addLayout(header_row)

        question_body = QWidget()
        question_col = QVBoxLayout(question_body)
        question_col.setContentsMargins(0, 0, 0, 0)
        question_col.setSpacing(6)
        q = _WrapLabel(question, _TEXT, 13, QFont.Weight.DemiBold)
        q.setObjectName("AskUserQuestion")
        question_col.addWidget(q)
        if details:
            # What exactly will be accessed, one target per line.
            target = _WrapLabel(details, _TEXT_2, 12)
            target.setObjectName("AskUserDetails")
            question_col.addWidget(target)
        self._question_box = _QuestionBox(question_body)
        # Until the dock calls fit_height(), a very long question scrolls after about eight lines.
        self._question_box.setMaximumHeight(fs(136))
        outer.addWidget(self._question_box)

        opt_col = QVBoxLayout()
        opt_col.setContentsMargins(0, 0, 0, 0)
        opt_col.setSpacing(8)
        for opt in self._options:
            label = opt.get("label", "")
            display_label = self._display_text(opt, "label")
            row = _OptionRow(label, display_label, self._display_text(opt, "description"), self)
            row.clicked.connect(lambda choice, visible=display_label: self._on_option(choice, visible))
            opt_col.addWidget(row)
        outer.addLayout(opt_col)

        if allow_free_text:
            ft_row = QHBoxLayout()
            ft_row.setContentsMargins(0, 0, 0, 0)
            ft_row.setSpacing(8)
            self._free_text = QLineEdit()
            self._free_text.setPlaceholderText(
                QCoreApplication.translate("AskUserCard", "Or type your own answer…")
            )
            self._free_text.setMinimumHeight(36)
            self._free_text.setFont(_mono(10))
            self._free_text.setStyleSheet(f"""
                QLineEdit {{
                    background-color: {_CANVAS};
                    color: {_TEXT};
                    border: 1px solid {_TEXT_4};
                    border-radius: 8px;
                    padding: 7px 10px;
                    font-size: {fs(13)}px;
                    selection-background-color: {_BLUE};
                }}
                QLineEdit:focus {{
                    border-color: {_BLUE};
                }}
            """)
            self._free_text.returnPressed.connect(self._on_free_text)
            ft_row.addWidget(self._free_text, 1)

            send = QPushButton(QCoreApplication.translate("AskUserCard", "Send"))
            send.setCursor(Qt.CursorShape.PointingHandCursor)
            send.setMinimumHeight(36)
            send.setMinimumWidth(72)
            send.setEnabled(False)
            send.setFont(_mono(10, QFont.Weight.DemiBold))
            send.setStyleSheet(f"""
                QPushButton {{
                    background-color: {_ACCENT};
                    color: {_SURFACE};
                    border: none;
                    border-radius: 8px;
                    padding: 7px 12px;
                    font-size: {fs(12)}px;
                    font-weight: 600;
                }}
                QPushButton:hover {{ background-color: {_ACCENT_HOV}; }}
                QPushButton:disabled {{ background-color: {_BORDER}; color: {_TEXT_3}; }}
            """)
            send.clicked.connect(self._on_free_text)
            self._free_text.textChanged.connect(
                lambda text: send.setEnabled(bool(text.strip()))
            )
            ft_row.addWidget(send)
            outer.addLayout(ft_row)
        else:
            self._free_text = None

        # ── Cancel / dismiss ─────────────────────────────────────────────
        # A user who ignores the card wedges the worker forever. This small
        # secondary button resolves the ask-user as cancelled via the same
        # ``submitted`` signal the option buttons use; ``_resolve_ask_user``
        # in chat_dock.py already forwards ``cancelled: True`` to the toolkit.
        # A permission prompt already has a "Deny" row (and Esc), so it gets no second
        # button that does the same thing.
        if not self._is_permission:
            cancel_row = QHBoxLayout()
            cancel_row.setContentsMargins(0, 0, 0, 0)
            cancel_row.addStretch(1)
            cancel = QPushButton(QCoreApplication.translate("AskUserCard", "Cancel"))
            cancel.setCursor(Qt.CursorShape.PointingHandCursor)
            cancel.setMinimumHeight(30)
            cancel.setFont(_mono(10))
            cancel.setStyleSheet(f"""
                QPushButton {{
                    background-color: transparent;
                    color: {_TEXT_3};
                    border: 1px solid {_BORDER_SOFT};
                    border-radius: 6px;
                    padding: 5px 12px;
                    font-size: {fs(11)}px;
                }}
                QPushButton:hover {{
                    background-color: {_SURFACE_2};
                    color: {_TEXT_2};
                    border-color: {_BORDER};
                }}
            """)
            cancel.clicked.connect(self._on_cancel)
            cancel_row.addWidget(cancel)
            outer.addLayout(cancel_row)

        # Install an event filter on the card (and its frame) so Escape is
        # intercepted here, before it can bubble to the dock's Esc-to-stop
        # handler. The dock only filters Esc on its input widget, but we also
        # install on ourselves to be defensive against any global shortcut.
        self.installEventFilter(self)

    def sizeHint(self):
        size = super().sizeHint()
        return QSize(max(420, size.width()), size.height())

    def showEvent(self, event):
        super().showEvent(event)
        if not self._shown.isValid():
            self._shown.start()

    def is_armed(self):
        """False for the first ARM_DELAY_MS after the card appears."""
        return self._shown.isValid() and self._shown.elapsed() >= self.ARM_DELAY_MS

    def focus_default(self):
        """Take keyboard focus without pre-selecting an answer.

        Whatever the user was typing when the card appeared then lands on the
        card and does nothing; Tab or the arrow keys move to the options and
        Esc cancels. A permission prompt stays like that. An ordinary question
        moves focus to its first (recommended) option once the arming delay is
        over, so Enter confirms it from then on.
        """
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        if not self._is_permission:
            elapsed = self._shown.elapsed() if self._shown.isValid() else 0
            self._first_option_timer.start(max(0, self.ARM_DELAY_MS - elapsed) + 10)

    def _focus_first_option(self):
        # Only if the user has not moved focus (Tab, a click, the free-text field) in the meantime.
        first = self.findChild(QFrame, "AskUserOptionRow")
        if first is not None and QApplication.focusWidget() is self:
            first.setFocus(Qt.FocusReason.TabFocusReason)

    def fit_height(self, width, max_height):
        """Return the card height at ``width``, at most ``max_height`` where possible.

        Above ``max_height`` only the question scrolls, so the options stay visible.
        """
        box = self._question_box
        box.setMaximumHeight(16777215)  # QWIDGETSIZE_MAX
        full = self.heightForWidth(width)
        if full > max_height:
            margins = self.layout().contentsMargins()
            question_h = box.heightForWidth(width - margins.left() - margins.right())
            box.setMaximumHeight(max(fs(54), question_h - (full - max_height)))
            full = self.heightForWidth(width)
        return full

    def focusNextPrevChild(self, forward):
        # Keep Tab inside the card: the dock behind the overlay must not take focus.
        stops = [
            w for w in self.findChildren(QWidget)
            if w.focusPolicy() in _TAB_STOPS and w.isEnabled() and w.isVisibleTo(self)
        ]
        if not stops:
            return True
        current = QApplication.focusWidget()
        index = stops.index(current) if current in stops else (-1 if forward else 0)
        reason = Qt.FocusReason.TabFocusReason if forward else Qt.FocusReason.BacktabFocusReason
        stops[(index + (1 if forward else -1)) % len(stops)].setFocus(reason)
        return True

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            self.focusNextPrevChild(event.key() == Qt.Key.Key_Down)
            event.accept()
            return
        super().keyPressEvent(event)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        lay = self.layout()
        # total…: includes the card's own border, which heightForWidth() leaves out (text lost 2 px).
        height = lay.totalHeightForWidth(width) if lay is not None else -1
        if height <= 0:
            height = super().sizeHint().height()
        return height

    def eventFilter(self, obj, event):
        # Intercept Escape at the card level so it cancels this ask-user
        # instead of bubbling up to the dock (whose Esc handler stops the
        # worker). We accept the event to prevent further propagation.
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self._on_cancel()
            event.accept()
            return True
        return super().eventFilter(obj, event)

    def _display_text(self, option, field):
        if self._trusted_presentation and f"display_{field}" in option:
            return option[f"display_{field}"]
        return option.get(field, "")

    def display_choice(self, choice):
        """Return the text of the selected row for the live transcript."""
        if self._selected_display_label is None:
            return choice
        return self._selected_display_label

    def _on_option(self, label, display_label):
        self._selected_display_label = display_label
        self.submitted.emit({"choice": label, "free_text": None})

    def _on_free_text(self):
        if self._free_text is None:
            return
        text = self._free_text.text().strip()
        if not text:
            return
        self.submitted.emit({"choice": None, "free_text": text})

    def _on_cancel(self):
        self.submitted.emit({"choice": None, "free_text": None, "cancelled": True})
