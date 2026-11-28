"""Sessions popup — searchable list anchored under the dock's Sessions button."""

from qgis.PyQt.QtCore import QCoreApplication, Qt
from qgis.PyQt.QtWidgets import (
    QApplication, QBoxLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QScrollArea, QToolButton, QVBoxLayout, QWidget,
)

from .formatting import format_relative_time
from .theme import (
    fs,
    sans_family,
    TOOLTIP_QSS,
    DOCK_SURFACE as _SURFACE,
    DOCK_SURFACE_2 as _SURFACE_2,
    DOCK_BORDER as _BORDER,
    DOCK_TEXT as _TEXT,
    DOCK_TEXT_3 as _TEXT_3,
    DOCK_TEXT_4 as _TEXT_4,
    DOCK_WARN as _WARN,
    DOCK_BLUE as _BLUE,
    DOCK_DANGER as _DANGER,
)


class _ElidedLabel(QLabel):
    """One-line label that ends in "…" instead of a hard cut (the row's tooltip has the full text)."""

    def __init__(self, text, parent=None):
        super().__init__(parent)
        self._full = text
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setMinimumWidth(1)  # let long names clip instead of widening the popup
        self.setText(text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, self.width()))


class _SessionRow(QFrame):
    """One clickable session: name, meta line, and hover-revealed rename/delete buttons."""

    def __init__(self, session, active, meta, on_open, on_rename, on_delete, on_move, parent=None):
        super().__init__(parent)
        self.name = session.get("name", "")
        self.setAccessibleName(f"{self.name}, {meta}")
        self._on_open = on_open
        self._on_move = on_move
        self.setObjectName("SessionRow")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        bg = _SURFACE_2 if active else "transparent"
        accent = _BLUE if active else "transparent"
        self.setStyleSheet(f"""
            QFrame#SessionRow {{
                background:{bg}; border:1px solid transparent; border-left:2px solid {accent}; border-radius:8px;
            }}
            QFrame#SessionRow:hover, QFrame#SessionRow:focus {{ background:{_SURFACE_2}; }}
            QFrame#SessionRow:focus {{ border-color:{_BLUE}; }}
        """ + TOOLTIP_QSS)
        tip = [self.name, meta]
        if session.get("size_warning"):
            tip.append(QCoreApplication.translate(
                "SessionPopup", "Large session: replies get slower. Consider starting a new one."
            ))
        self.setToolTip("\n".join(tip))
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 7, 6, 7)
        row.setSpacing(6)

        col = QVBoxLayout()
        col.setSpacing(2)
        title = _ElidedLabel(self.name)
        title.setStyleSheet(
            f"color:{_TEXT}; background:transparent; font-family:{sans_family()};"
            f" font-size:{fs(12.5)}px; font-weight:600;"
        )
        sub = _ElidedLabel(meta)
        color = _BLUE if active else (_WARN if session.get("size_warning") else _TEXT_3)
        sub.setStyleSheet(
            f"color:{color}; background:transparent;"
            f" font-family:{sans_family()}; font-size:{fs(11)}px;"
        )
        col.addWidget(title)
        col.addWidget(sub)
        row.addLayout(col, 1)

        self._actions = []
        for glyph, tip, hover, handler in (
            ("✎", QCoreApplication.translate("SessionPopup", "Rename session"), _TEXT, on_rename),
            ("✕", QCoreApplication.translate("SessionPopup", "Delete session"), _DANGER, on_delete),
        ):
            btn = QToolButton()
            btn.setText(glyph)
            btn.setToolTip(tip)
            btn.setAccessibleName(tip)
            btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            btn.setFixedSize(fs(12) + 12, fs(12) + 12)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                f"QToolButton {{ color:{_TEXT_3}; background:transparent; border:none;"
                f" border-radius:6px; font-size:{fs(12)}px; }}"
                f"QToolButton:hover, QToolButton:focus {{ color:{hover}; background:{_SURFACE}; }}"
            )
            btn.clicked.connect(lambda _checked=False, h=handler: h())
            policy = btn.sizePolicy()
            policy.setRetainSizeWhenHidden(True)  # no layout jump on hover
            btn.setSizePolicy(policy)
            btn.setVisible(False)
            self._actions.append(btn)
            row.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
        QApplication.instance().focusChanged.connect(self._update_action_focus)

    def _show_actions(self, visible):
        for btn in self._actions:
            btn.setVisible(visible)

    def enterEvent(self, event):
        super().enterEvent(event)
        self._show_actions(True)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._update_action_focus(None, QApplication.focusWidget())

    def _update_action_focus(self, _previous, current):
        focused = current is self or (current is not None and self.isAncestorOf(current))
        self._show_actions(focused or self.underMouse())

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self._on_open()
            event.accept()
        elif event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            self._on_move(1 if event.key() == Qt.Key.Key_Down else -1)
            event.accept()
        else:
            super().keyPressEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_open()


class SessionPopup(QFrame):
    """Frameless popup with search, creation, and recent sessions newest first."""

    def __init__(self, sessions, active_id, on_open, on_new, on_rename, on_delete,
                 format_size, parent=None):
        super().__init__(parent, Qt.WindowType.Popup)
        self.setObjectName("SessionPopup")
        self.setStyleSheet(f"""
            QFrame#SessionPopup {{
                background:{_SURFACE}; border:1px solid {_BORDER}; border-radius:12px;
            }}
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.search = QLineEdit()
        self.search.setPlaceholderText(QCoreApplication.translate("SessionPopup", "Search sessions…"))
        self.search.setAccessibleName(self.search.placeholderText())
        self.search.setStyleSheet(f"""
            QLineEdit {{
                background:{_SURFACE_2}; color:{_TEXT}; border:1px solid {_TEXT_4};
                border-radius:7px; padding:5px 8px; font-family:{sans_family()}; font-size:{fs(12)}px;
                selection-background-color:{_BLUE};
            }}
            QLineEdit:focus {{ border-color:{_BLUE}; }}
        """)
        top.addWidget(self.search, 1)
        new_btn = QPushButton(QCoreApplication.translate("SessionPopup", "+ New"))
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.setStyleSheet(f"""
            QPushButton {{
                color:{_TEXT}; background:{_SURFACE_2}; border:1px solid {_BORDER};
                border-radius:7px; padding:5px 10px; font-size:{fs(12)}px;
            }}
            QPushButton:hover {{ border-color:{_TEXT_3}; }}
        """)
        new_btn.clicked.connect(lambda: self._then(on_new))
        top.addWidget(new_btn)
        outer.addLayout(top)
        self._top = top
        self._new_button = new_btn

        body = QWidget()
        body.setStyleSheet("background:transparent;")
        self._list = QVBoxLayout(body)
        self._list.setContentsMargins(0, 0, 0, 0)
        self._list.setSpacing(2)
        self._rows = []
        ordered = sorted(sessions, key=lambda s: str(s.get("updated_at") or ""), reverse=True)
        for session in ordered:
            sid = session["id"]
            active = sid == active_id
            when = format_relative_time(session.get("updated_at"))
            current = QCoreApplication.translate("SessionPopup", "Current") if active else ""
            bits = [current, when, format_size(session.get("size_bytes", 0))]
            row = _SessionRow(
                session, active, "  ·  ".join(b for b in bits if b),
                # Opening the session that is already open only closes the popup; switching
                # to it would stop its running task.
                on_open=(self.close if active else lambda sid=sid: self._then(on_open, sid)),
                on_rename=lambda sid=sid: self._then(on_rename, sid),
                on_delete=lambda sid=sid: self._then(on_delete, sid),
                on_move=self._move_focus,
            )
            self._rows.append(row)
            self._list.addWidget(row)
        self._empty = QLabel(QCoreApplication.translate("SessionPopup", "No matching sessions"))
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.setStyleSheet(f"color:{_TEXT_3}; background:transparent; padding:12px; font-size:{fs(11)}px;")
        self._empty.setVisible(not self._rows)
        self._list.addWidget(self._empty)
        self._list.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        # The scroll area contains independently focusable session controls.
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet(f"""
            QScrollArea {{ border:none; background:transparent; }}
            QScrollBar:vertical {{ background:transparent; width:6px; }}
            QScrollBar::handle:vertical {{ background:{_TEXT_4}; border-radius:3px; min-height:24px; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0; }}
        """)
        scroll.setWidget(body)
        scroll.setMaximumHeight(380)
        row_height = self._rows[0].sizeHint().height() + 2 if self._rows else 52
        scroll.setMinimumHeight(min(380, max(60, row_height * len(self._rows))))
        outer.addWidget(scroll)
        self._scroll = scroll

        hint = QLabel(QCoreApplication.translate("SessionPopup", "Latest 20 sessions are kept"))
        hint.setStyleSheet(f"color:{_TEXT_3}; background:transparent; font-size:{fs(10)}px; padding:0 4px;")
        hint.setWordWrap(True)
        outer.addWidget(hint)

        self.search.textChanged.connect(self._filter)
        self.search.returnPressed.connect(self._open_first)
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)

    def _then(self, fn, *args):
        """Close the popup first so follow-up dialogs aren't stacked under it."""
        self.close()
        fn(*args)

    def _filter(self, text):
        q = (text or "").strip().lower()
        shown = 0
        for row in self._rows:
            visible = q in row.name.lower()
            row.setVisible(visible)
            shown += visible
        self._empty.setVisible(shown == 0)

    def _move_focus(self, step):
        """Up/Down: walk the visible rows; Up from the first row returns to the search field."""
        rows = [row for row in self._rows if row.isVisible()]
        current = QApplication.focusWidget()
        index = next(
            (i for i, row in enumerate(rows) if current is not None and (row is current or row.isAncestorOf(current))),
            None,
        )
        if index is None:
            index = -1 if step > 0 else len(rows)
        index += step
        if not rows or index < 0:
            self.search.setFocus(Qt.FocusReason.TabFocusReason)
            return
        row = rows[min(index, len(rows) - 1)]
        row.setFocus(Qt.FocusReason.TabFocusReason)
        self._scroll.ensureWidgetVisible(row)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up):  # from the search field
            self._move_focus(1 if event.key() == Qt.Key.Key_Down else -1)
            event.accept()
        else:
            super().keyPressEvent(event)

    def _open_first(self):
        for row in self._rows:
            if row.isVisible():
                row._on_open()
                return

    def show_below(self, anchor, width):
        self.search.ensurePolished()
        self.ensurePolished()
        margins = self.layout().contentsMargins()
        border = self.contentsMargins()  # the popup's own 1 px frame also narrows the row
        search_width = self.search.fontMetrics().horizontalAdvance(self.search.placeholderText()) + 20
        row_width = (
            border.left() + border.right() + margins.left() + margins.right() + search_width
            + self._top.spacing() + self._new_button.sizeHint().width()
        )
        self._top.setDirection(
            QBoxLayout.Direction.TopToBottom if row_width > width else QBoxLayout.Direction.LeftToRight
        )
        self.setFixedWidth(width)
        # Height for THIS width: adjustSize() measured the wrapped hint at the unconstrained width.
        self.setFixedHeight(self.layout().totalHeightForWidth(width))
        pos = anchor.mapToGlobal(anchor.rect().bottomRight())
        pos.setX(pos.x() - width)
        pos.setY(pos.y() + 4)
        self.move(pos)
        self.show()
