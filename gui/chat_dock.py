"""The in-QGIS chat dock: minimal, refined chat interface.

Inspired by Dribbble's "Minimal Chat Box UI" — clean off-white surface,
soft pill input, restrained type, generous spacing. Works in light
mode (default) and respects QGIS's own theme via neutral grays.
"""

import html
import json
import math
import sys
import threading
import time
from collections import deque

from qgis.gui import QgsDockWidget
from qgis.PyQt.QtCore import (
    QCoreApplication, QLocale, QPoint, QRectF, QSize, Qt, QEvent, QThread, pyqtSignal, QTimer,
)
from qgis.PyQt.QtGui import (
    QColor, QFont, QFontMetricsF, QPainter, QTextCursor, QTextDocument, QTextOption,
)
from qgis.PyQt.QtWidgets import (
    QApplication,
    QBoxLayout,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from .. import config as config_mod
from ..backends import providers
from ..backends.feedback import BackendFeedback
from .backend_feedback import display_backend_feedback
from ..backends.base import AgentEvent, EventType, should_compact
from ..core.dev_logging import log_ttft_event, new_trace_id
from ..core.input_metrics import input_box_metrics
from ..core.qt_compat import QUEUED_CONNECTION
from ..core.session_store import SessionStore
from .agent_turn_bubble import AgentTurnBubble, _SPINNER_FRAMES
from .chart_widget import ChartWidget
from .download_card import DownloadWidget
from .gif_widget import GifWidget
from .message_bubble import MessageContainer
from .stats_widget import StatsWidget
from .typing_indicator import TypingIndicator
from .ask_user_card import AskUserCard
from .formatting import format_elapsed, format_relative_time, humanize_tool_name
from .session_popup import SessionPopup
from .theme import (
    chevron_icon,
    fs,
    ui_font,
    sans_family,
    DOCK_CANVAS as _CANVAS,
    DOCK_BLUE as _BLUE,
    DOCK_SURFACE as _SURFACE,
    DOCK_SURFACE_2 as _SURFACE_2,
    DOCK_BORDER as _BORDER,
    DOCK_BORDER_SOFT as _BORDER_SOFT,
    DOCK_TEXT as _TEXT,
    DOCK_TEXT_2 as _TEXT_2,
    DOCK_TEXT_3 as _TEXT_3,
    DOCK_TEXT_4 as _TEXT_4,
    DOCK_ACCENT as _ACCENT,
    DOCK_ACCENT_DIM as _ACCENT_DIM,
    DOCK_ACCENT_HOV as _ACCENT_HOV,
    DOCK_WARN as _WARN,
    DOCK_SUCCESS as _SUCCESS,
    DOCK_DANGER as _DANGER,
    TOOLTIP_QSS,
)
_STREAM_COALESCE_INTERVAL_S = 0.008   # ~120fps — tight enough to feel instant
_STREAM_COALESCE_MAX_CHARS = 4096     # smaller burst ceiling for finer granularity
_STREAM_RENDER_INTERVAL_S = 0.016     # ~60fps base — perceptually "realtime smooth"

_MAX_EVENTS_BUFFERED = 1000
_BUFFER_DROP_COUNT = 500

_MAX_TURN_TEXT_CHARS = 200_000
_MAX_THINKING_TEXT_CHARS = 50_000
_MAX_PASTE_CHARS = 20_000  # warn before pasting blocks larger than this


class _ElidedLabel(QLabel):
    """One-line label that paints "…" when it is too narrow; ``text()`` keeps the full string."""

    def __init__(self, color, font):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setFont(font)
        self._color = QColor(color)

    def set_color(self, color):
        self._color = QColor(color)
        self.update()

    def natural_width(self):
        # Not sizeHint(): QLabel folds a fixed width into it, and _fit_status sets one.
        return self.fontMetrics().horizontalAdvance(self.text()) + 2

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, event):
        option = QTextOption(Qt.AlignmentFlag.AlignVCenter)
        option.setWrapMode(QTextOption.WrapMode.NoWrap)
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width())
        painter = QPainter(self)
        painter.setPen(self._color)
        painter.drawText(QRectF(self.rect()), text, option)
        painter.end()


class _ComposerInput(QTextEdit):
    """Chat input. Every paste route (shortcut, context menu, middle click, drop) passes one size check."""

    def insertFromMimeData(self, source):
        count = len(source.text()) if source.hasText() else 0
        if count > _MAX_PASTE_CHARS:
            reply = QMessageBox.question(
                self,
                QCoreApplication.translate("ChatDock", "Large paste"),
                QCoreApplication.translate(
                    "ChatDock",
                    "You are pasting {count} characters.\n\n"
                    "A message this long is slower and uses more of the model's context. Paste anyway?"
                ).format(count=QLocale().toString(count)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        super().insertFromMimeData(source)


class ChatWorker(QThread):
    event = pyqtSignal(object)
    finished_history = pyqtSignal(object)

    def __init__(
        self,
        backend,
        message,
        history,
        parent=None,
        trace_id=None,
        trace_started_at=None,
    ):
        super().__init__(parent)
        self._backend = backend
        self._message = message
        self._history = history
        self._trace_id = trace_id
        self._trace_started_at = trace_started_at
        self._first_text_received = False
        self._stop = False
        self._coalesce_type = None
        self._coalesce_text = ""
        self._last_coalesce_flush = time.monotonic()
        self._event_buffer = deque()
        self._last_buffer_flush = time.monotonic()

    def stop(self):
        self._stop = True
        try:
            cancel = getattr(self._backend, "cancel_current_request", None)
            if callable(cancel):
                cancel()
        except Exception:  # nosec B110
            pass

    def run(self):
        log_ttft_event(
            "worker_started",
            trace_id=self._trace_id,
            started_at=self._trace_started_at,
        )
        try:
            history = self._backend.send(
                self._message, self._history, self._emit_event, lambda: self._stop
            )
            self._flush_coalesced_event()
            self.finished_history.emit(history)
        except Exception:
            import traceback
            e = sys.exc_info()[1]
            try:
                self._flush_coalesced_event()
                self.event.emit(AgentEvent(EventType.ERROR, {
                    "error": f"{type(e).__name__}: {str(e)[:200]}",
                    "traceback": traceback.format_exc(),
                }))
            except RuntimeError:
                # Widget already deleted (QGIS shutting down)
                pass
            try:
                self.finished_history.emit(None)
            except RuntimeError:
                # Widget already deleted (QGIS shutting down)
                pass
        finally:
            # Ensure we clean up even on unexpected errors
            try:
                self._stop = False  # Reset for potential reuse
            except Exception:  # nosec B110
                pass

    def _emit_event(self, ev):
        """Emit backend events with source-side backpressure for text floods.

        Qt queues cross-thread signals. If a backend emits thousands of token
        deltas, queueing each token can make QGIS feel stuck even if each paint
        is cheap. Coalescing adjacent TEXT/THINKING deltas preserves content and
        ordering while sharply reducing queued signal count. Non-stream events
        are buffered and flushed so the signal queue never grows unbounded.
        """
        if ev.type in (EventType.TEXT, EventType.THINKING):
            delta = ev.data.get("text", "")
            if delta:
                if ev.type == EventType.TEXT and not self._first_text_received:
                    self._first_text_received = True
                    log_ttft_event(
                        "first_text_received",
                        trace_id=self._trace_id,
                        started_at=self._trace_started_at,
                    )
                    self._flush_coalesced_event()
                    try:
                        self.event.emit(ev)
                    except RuntimeError:
                        return
                    log_ttft_event(
                        "first_text_emitted",
                        trace_id=self._trace_id,
                        started_at=self._trace_started_at,
                    )
                    return
                if isinstance(delta, BackendFeedback):
                    self._flush_coalesced_event()
                    self._event_buffer.append(ev)
                    self._flush_event_buffer()
                    return
                if self._coalesce_type is not None and self._coalesce_type != ev.type:
                    self._flush_coalesced_event()
                self._coalesce_type = ev.type
                self._coalesce_text += delta
                now = time.monotonic()
                has_coalesce_max = len(self._coalesce_text) >= _STREAM_COALESCE_MAX_CHARS
                is_coalesce_stale = now - self._last_coalesce_flush >= _STREAM_COALESCE_INTERVAL_S
                if has_coalesce_max or is_coalesce_stale:
                    self._flush_coalesced_event(now)
                return

        self._flush_coalesced_event()
        self._event_buffer.append(ev)
        if len(self._event_buffer) > _MAX_EVENTS_BUFFERED:
            for _ in range(_BUFFER_DROP_COUNT):
                if self._event_buffer:
                    self._event_buffer.popleft()
        self._flush_event_buffer()

    def _flush_event_buffer(self):
        while self._event_buffer:
            ev = self._event_buffer.popleft()
            try:
                self.event.emit(ev)
            except RuntimeError:
                pass

    def _flush_coalesced_event(self, now=None):
        if self._coalesce_text and self._coalesce_type is not None:
            try:
                self._event_buffer.append(AgentEvent(self._coalesce_type, {"text": self._coalesce_text}))
            except RuntimeError:
                pass
            self._coalesce_type = None
            self._coalesce_text = ""
            self._last_coalesce_flush = now if now is not None else time.monotonic()
        self._flush_event_buffer()


class ChatDock(QgsDockWidget):
    _ask_user_signal = pyqtSignal(str, object, bool, object)
    _ask_user_expired_signal = pyqtSignal(object)

    def __init__(
        self,
        get_backend,
        open_settings,
        request_cancel,
        toolkit=None,
        parent=None,
        session_store=None,
        show_startup_picker=True,
    ):
        super().__init__("AgenticGIS", parent)
        self.setObjectName("AgenticGisDock")
        self._get_backend = get_backend
        self._open_settings = open_settings
        self._request_cancel = request_cancel
        self._toolkit = toolkit
        self._default_session_title = QCoreApplication.translate("ChatDock", "New session")
        self._session_store = session_store or SessionStore(default_name=self._default_session_title)
        self._active_session_id = self._session_store.active_session()["id"]
        self._show_startup_picker = bool(show_startup_picker)
        self._startup_picker_shown = False
        self._transcript_events = []
        self._restoring_transcript = False
        self._current_turn_event = None
        self._history = []
        self._history_generation = 0  # incremented on every send + session switch
        self._prompt_history = []
        self._prompt_history_index = None
        self._prompt_history_draft = ""
        self._worker = None
        self._stop_requested = False
        self._streaming = False
        self._last_prewarm_at = 0.0
        self._pending_tool = None
        self._typing_widget = None
        self._current_agent_turn = None   # AgentTurnBubble for the active turn
        self._current_tool_row = None      # ToolRowWidget awaiting its result
        self._current_feedback = None
        self._current_text = ""            # accumulated final-answer text
        self._tool_progress_text = ""      # temporary visible text while a tool runs
        self._showing_tool_progress = False
        self._pending_stream_render = False
        self._pending_stream_kind = None
        self._pending_stream_scroll = False
        self._last_stream_render_at = 0.0
        self._ttft_trace_id = None
        self._ttft_started_at = None
        self._turn_started_at = None
        self._ttft_first_ui_render_logged = False
        self._thinking_display = ""
        self._thinking_text = ""           # accumulated thinking/progress text
        self._thinking_started = False     # whether add_thinking_block was called this turn
        self._current_text_truncated = False
        self._ask_user_card = None
        self._ask_user_payload = None
        self._ask_user_request = None      # toolkit request the visible card belongs to (None: agent question)
        self._ask_user_question = ""
        self._scroll_locked = False
        self._follow_layout_until = 0.0    # monotonic deadline for following freshly laid-out content
        self._programmatic_scroll = False
        self._status_phase = 0
        self._status_text = QCoreApplication.translate("ChatDock", "Ready")
        self._status_cancelled = False
        self._status_color = _TEXT_3
        self._status_icon = "✓"
        self._status_spinning = False
        self._status_started_at = time.monotonic()
        self._status_session_name = self._default_session_title
        self._setup_problem = ""           # translated reason the backend cannot run yet ("" = ready)
        self._ui_rebuild_pending = False   # text size changed mid-turn; rebuild when the turn ends
        self._build_ui()
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(120)
        self._status_timer.timeout.connect(self._tick_status)
        self._stream_render_timer = QTimer(self)
        self._stream_render_timer.setSingleShot(True)
        self._stream_render_timer.timeout.connect(self._flush_stream_render)
        self._set_idle_status()
        self._ask_user_signal.connect(self._show_toolkit_ask_user, QUEUED_CONNECTION)
        # The toolkit reports a timed-out prompt from its worker thread: queue it to the UI thread.
        self._ask_user_expired_signal.connect(self._on_ask_user_expired, QUEUED_CONNECTION)
        if self._toolkit is not None:
            self._toolkit.set_ask_user_emitter(
                self._emit_ask_user_threadsafe
            )
            set_expired = getattr(self._toolkit, "set_ask_user_expired_listener", None)
            if set_expired is not None:
                set_expired(self._ask_user_expired_signal.emit)
        self.refresh_composer()
        self._restore_active_session()

    # ------------------------------------------------------------------ #
    def _build_ui(self):
        self.setStyleSheet(f"""
            QgsDockWidget {{
                background-color: {_CANVAS};
                border: none;
            }}
        """)

        # Scoped by object name: a selector-less rule would also restyle every tooltip, menu
        # and message box raised from a child.
        container = QWidget()
        container.setObjectName("AgenticDockBody")
        container.setStyleSheet(f"QWidget#AgenticDockBody {{ background-color: {_CANVAS}; }}" + TOOLTIP_QSS)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # -- Top bar (slim, no chrome) ----------------------------------- #
        top = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._top_bar_layout = top
        top.setContentsMargins(16, 10, 10, 10)
        top.setSpacing(4)

        # Status = mark + session name + state. The state keeps its natural width and the
        # session name elides into what is left (_fit_status), so a narrow dock never hides
        # what the agent is doing. Ignored: the status must not force the dock wider.
        status_wrap = QWidget()
        self._status_wrap = status_wrap
        status_wrap.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        status_wrap.setMinimumHeight(fs(16))
        status_row = QHBoxLayout(status_wrap)
        status_row.setContentsMargins(0, 0, 4, 0)
        status_row.setSpacing(6)
        self._status_mark = QLabel()
        self._status_mark.setTextFormat(Qt.TextFormat.RichText)
        self._status_mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status_mark.setFixedWidth(fs(14))  # fixed, so the name does not shift between ● / spinner / !
        self.status = _ElidedLabel(_TEXT, ui_font(13, QFont.Weight.DemiBold))  # session name
        self._status_sep = QLabel("·")
        self._status_sep.setFont(ui_font(12))
        self._status_sep.setStyleSheet(f"color: {_TEXT_4};")
        self._status_state = _ElidedLabel(_TEXT_3, ui_font(12))
        for part in (self._status_mark, self.status, self._status_sep, self._status_state):
            status_row.addWidget(part)
        status_row.addStretch(1)
        top.addWidget(status_wrap, 1)

        controls = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._top_bar_controls = controls
        controls.setSpacing(4)
        settings_label = QCoreApplication.translate("ChatDock", "Settings")
        for label, tip in (
            (settings_label, settings_label),
            (
                QCoreApplication.translate("ChatDock", "Sessions ⌄"),
                QCoreApplication.translate("ChatDock", "Chat sessions"),
            ),
        ):
            btn = QPushButton(label)
            btn.setToolTip(tip)
            btn.setMinimumSize(80, max(28, fs(12) + 12))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFont(ui_font(12))
            btn.setStyleSheet(f"""
                QPushButton {{
                    font-size: {fs(12)}px;
                    border: 1px solid transparent;
                    border-radius: 6px;
                    background: transparent;
                    color: {_TEXT_3};
                    padding: 0px 9px;
                }}
                QPushButton:hover {{
                    background-color: {_SURFACE_2};
                    color: {_TEXT};
                }}
                QPushButton:focus {{ border-color: {_BLUE}; }}
            """)
            controls.addWidget(btn)

        self._settings_btn = controls.itemAt(0).widget()
        self._session_btn = controls.itemAt(1).widget()
        # The "⌄" glyph comes from a fallback font and sits below the text's centre line, so
        # drop it from the (translated) label and paint the chevron as a trailing icon.
        self._session_btn.setText(self._session_btn.text().replace("⌄", "").strip())
        self._session_btn.setIcon(chevron_icon(_TEXT_3, fs(10)))
        self._session_btn.setIconSize(QSize(fs(10) + 4, fs(10)))
        self._session_btn.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        top.addLayout(controls)
        self._settings_btn.clicked.connect(self._open_settings)
        self._session_btn.clicked.connect(self._show_session_popup)
        layout.addLayout(top)

        # -- Hairline divider -------------------------------------------- #
        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setFixedHeight(1)
        divider.setStyleSheet(f"background-color: {_BORDER_SOFT}; border: none;")
        layout.addWidget(divider)
        self._top_bar_divider = divider

        # -- Scrollable transcript --------------------------------------- #
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet(f"""
            QScrollArea {{
                border: none;
                background-color: {_CANVAS};
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 6px;
                margin: 4px 2px 4px 0;
            }}
            QScrollBar::handle:vertical {{
                background: {_TEXT_4};
                border-radius: 3px;
                min-height: 30px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: {_TEXT_2};
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0;
            }}
        """)

        self.transcript_widget = QWidget()
        self.transcript_widget.setObjectName("AgenticTranscript")
        self.transcript_widget.setStyleSheet(f"QWidget#AgenticTranscript {{ background-color: {_CANVAS}; }}")
        self.transcript_layout = QVBoxLayout(self.transcript_widget)
        self.transcript_layout.setContentsMargins(0, 16, 0, 16)
        self.transcript_layout.setSpacing(16)
        self.transcript_layout.addStretch(1)

        self.scroll.setWidget(self.transcript_widget)
        layout.addWidget(self.scroll, 1)
        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scroll_changed)
        self.scroll.verticalScrollBar().rangeChanged.connect(self._on_scroll_range_changed)
        # Clamp transcript width to viewport — prevents any child widget from
        # forcing horizontal overflow and unwanted sideways scrolling.
        self.scroll.viewport().installEventFilter(self)

        # -- First-run hint, shown over the transcript while it has no messages -- #
        self._empty_hint = QWidget(self.scroll)
        hint_layout = QVBoxLayout(self._empty_hint)
        hint_layout.setContentsMargins(24, 0, 24, 0)
        hint_layout.setSpacing(12)
        hint_layout.addStretch(1)
        self._empty_hint_label = QLabel()
        self._empty_hint_label.setTextFormat(Qt.TextFormat.PlainText)
        self._empty_hint_label.setWordWrap(True)
        self._empty_hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_hint_label.setFont(ui_font(13))
        self._empty_hint_label.setStyleSheet(f"color: {_TEXT_3};")
        hint_layout.addWidget(self._empty_hint_label)
        self._empty_hint_btn = QPushButton(QCoreApplication.translate("ChatDock", "Settings"))
        self._empty_hint_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._empty_hint_btn.setMinimumHeight(max(28, fs(12) + 12))
        self._empty_hint_btn.setStyleSheet(f"""
            QPushButton {{
                font-size: {fs(12)}px; font-weight: 600;
                border: 1px solid {_ACCENT}; border-radius: 6px;
                background: {_ACCENT}; color: {_CANVAS};
                padding: 0px 14px;
            }}
            QPushButton:hover {{ background: {_ACCENT_HOV}; }}
            QPushButton:focus {{ border-color: {_BLUE}; }}
        """)
        self._empty_hint_btn.clicked.connect(self._open_settings)
        hint_layout.addWidget(self._empty_hint_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        hint_layout.addStretch(1)
        self._update_empty_state()

        # -- Composer card: input on top, chips + send/stop underneath ------ #
        input_wrap = QWidget()
        self._input_wrap = input_wrap  # kept for layout lookups in _show_ask_user
        input_wrap.setObjectName("AgenticComposerWrap")
        input_wrap.setStyleSheet(f"QWidget#AgenticComposerWrap {{ background-color: {_CANVAS}; }}")
        input_bar = QVBoxLayout(input_wrap)
        input_bar.setContentsMargins(10, 6, 10, 10)
        input_bar.setSpacing(0)

        composer = QFrame()
        self._composer = composer
        composer.setObjectName("Composer")
        composer.setStyleSheet(self._composer_style(_BORDER))
        composer_layout = QVBoxLayout(composer)
        composer_layout.setContentsMargins(12, 8, 8, 8)
        composer_layout.setSpacing(6)

        # Input field — sized by _resize_input via input_box_metrics
        input_frame = QFrame()
        input_frame.setObjectName("ComposerInput")
        input_frame.setStyleSheet("QFrame#ComposerInput { background: transparent; border: none; }")
        self._input_frame = input_frame
        self._input_min_h = 28
        self._input_frame_min_h = 30
        input_frame.setMinimumHeight(self._input_frame_min_h)
        field_row = QHBoxLayout(input_frame)
        field_row.setContentsMargins(0, 0, 0, 0)
        field_row.setSpacing(0)

        self.input = _ComposerInput()
        self.input.setPlaceholderText(QCoreApplication.translate("ChatDock", "Ask AgenticGIS…  (↑ for history)"))
        self.input.setAcceptRichText(False)
        self.input.setTabChangesFocus(True)
        self.input.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.input.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.input.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.input.setFixedHeight(self._input_min_h)
        self.input.document().setDocumentMargin(0)
        input_font = QFont()
        input_font.setPixelSize(fs(13))
        self.input.setFont(input_font)
        self.input.setStyleSheet(f"""
            QTextEdit {{
                font-family: {sans_family()};
                font-size: {fs(13)}px;
                border: none;
                background: transparent;
                color: {_TEXT};
                padding: 0px;
                selection-background-color: {_BLUE};
            }}
            QTextEdit QScrollBar:vertical {{
                background: transparent;
                width: 4px;
                margin: 2px 0 2px 0;
            }}
            QTextEdit QScrollBar::handle:vertical {{
                background: {_TEXT_4};
                border-radius: 2px;
                min-height: 18px;
            }}
            QTextEdit QScrollBar::add-line:vertical, QTextEdit QScrollBar::sub-line:vertical {{
                height: 0;
            }}
        """)
        self.input.textChanged.connect(self._resize_input)
        self.input.textChanged.connect(self._update_send_enabled)
        self._resize_input()
        field_row.addWidget(self.input, 1, Qt.AlignmentFlag.AlignVCenter)
        composer_layout.addWidget(input_frame)

        chip_row = QHBoxLayout()
        chip_row.setContentsMargins(0, 0, 0, 0)
        chip_row.setSpacing(6)
        self._conn_chip = self._make_chip()
        self._model_chip = self._make_chip()
        chip_row.addWidget(self._conn_chip)
        chip_row.addWidget(self._model_chip)
        chip_row.addStretch(1)

        # Send / Stop — round button at the right of the chip row
        self.send_btn = QPushButton("↑")
        self.send_btn.setToolTip(QCoreApplication.translate("ChatDock", "Send (Enter) · New line (Shift+Enter)"))
        self.send_btn.setAccessibleName(self.send_btn.toolTip())
        # Same height as the chips beside it, so the glyph keeps its room at large text sizes.
        action = max(28, fs(11) + 10)
        self.send_btn.setFixedSize(action, action)
        self.send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_btn.setStyleSheet(f"""
            QPushButton {{
                font-size: {action // 2}px; font-weight: 700;
                border: 2px solid {_ACCENT}; border-radius: {action // 2}px;
                background: {_ACCENT}; color: {_CANVAS};
            }}
            QPushButton:hover {{ background-color: {_ACCENT_HOV}; border-color: {_ACCENT_HOV}; }}
            QPushButton:pressed {{ background-color: {_ACCENT_DIM}; border-color: {_ACCENT_DIM}; }}
            QPushButton:disabled {{ background-color: {_BORDER}; border-color: {_BORDER}; color: {_TEXT_3}; }}
            QPushButton:focus {{ border-color: {_BLUE}; }}
        """)
        self.send_btn.clicked.connect(self._on_send)
        self._update_send_enabled()
        chip_row.addWidget(self.send_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.stop_btn = QPushButton("■")
        self.stop_btn.setToolTip(QCoreApplication.translate("ChatDock", "Stop (Esc)"))
        self.stop_btn.setAccessibleName(self.stop_btn.toolTip())
        self.stop_btn.setFixedSize(action, action)
        self.stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_btn.setStyleSheet(f"""
            QPushButton {{
                font-size: {action * 5 // 14}px;
                border: 1px solid {_DANGER}; border-radius: {action // 2}px;
                background: {_SURFACE_2}; color: {_DANGER};
            }}
            QPushButton:hover {{ background: {_BORDER}; }}
            QPushButton:disabled {{ color: {_TEXT_3}; border-color: {_BORDER}; }}
            QPushButton:focus {{ border-color: {_BLUE}; }}
        """)
        self.stop_btn.clicked.connect(self._on_stop)
        self.stop_btn.setEnabled(False)
        self.stop_btn.setVisible(False)
        chip_row.addWidget(self.stop_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        composer_layout.addLayout(chip_row)

        input_bar.addWidget(composer)
        layout.addWidget(input_wrap)

        self.setWidget(container)

        # Install event filter on the input widget so Enter-to-send works
        self.input.installEventFilter(self)
        self.input.viewport().installEventFilter(self)
        status_wrap.installEventFilter(self)  # refit the status when its width changes

    def _make_chip(self):
        chip = QPushButton("")
        chip.setCursor(Qt.CursorShape.PointingHandCursor)
        # Qt ignores border-radius entirely if it exceeds half the height, so pin both.
        h = fs(11) + 10
        chip.setMinimumSize(24, h)
        chip.setMaximumHeight(h)
        chip.setStyleSheet(f"""
            QPushButton {{
                color: {_TEXT_2}; background: {_SURFACE_2};
                border: 1px solid {_BORDER}; border-radius: {h // 2 - 1}px;
                padding: 0px 9px; font-size: {fs(11)}px;
            }}
            QPushButton:hover {{ color: {_TEXT}; border-color: {_TEXT_3}; }}
            QPushButton:focus {{ border-color: {_BLUE}; }}
        """)
        chip.clicked.connect(self._open_settings)
        return chip

    @staticmethod
    def _connection_labels(*, display=True):
        """``(connection, model)`` from the saved settings, for chips and footers."""
        try:
            cfg = config_mod.Config()
            mode = cfg.get("connection_mode")
            if mode in (config_mod.MODE_CLI_TOOL, config_mod.MODE_SUBSCRIPTION):
                return f"CLI · {cfg.get('cli_tool') or 'claude'}", cfg.get("cli_model") or ""
            if mode == config_mod.MODE_CUSTOM:
                return (
                    QCoreApplication.translate("ChatDock", "Custom endpoint") if display else "Custom endpoint"
                ), cfg.get("custom_model") or cfg.get("model") or ""
            provider = providers.get_provider(cfg.get("provider")) or {}
            return provider.get("label") or "API", cfg.get("model") or ""
        except Exception:
            return (QCoreApplication.translate("ChatDock", "Not configured") if display else "Not configured"), ""

    def refresh_composer(self):
        """Re-read the connection settings into the composer chips."""
        conn, model = self._connection_labels()
        self._composer_labels = (conn, model or QCoreApplication.translate("ChatDock", "Default model"))
        for chip, text in zip((self._conn_chip, self._model_chip), self._composer_labels):
            chip.setToolTip(
                QCoreApplication.translate("ChatDock", "{label} — click to change in Settings").format(label=text)
            )
            chip.setAccessibleName(text)
        self._fit_composer_labels()
        if self.isVisible():
            self._refresh_setup_state()

    def rebuild_ui(self):
        """Rebuild every widget at the current text size, keeping the session and the draft.

        Font sizes are baked into widgets when they are built, so a changed "Font size" setting
        would otherwise leave the dock at mixed sizes until QGIS restarts. While a turn or a
        question is active this defers itself to the end of the turn and returns False.
        """
        if self._worker is not None or self._ask_user_card is not None:
            self._ui_rebuild_pending = True
            return False
        self._ui_rebuild_pending = False
        draft = self.input.toPlainText()
        self._save_current_session(immediate=True)
        old = self.widget()
        self._build_ui()  # setWidget() only detaches the previous container
        old.deleteLater()
        self.refresh_composer()
        self._restore_active_session()  # re-creates the transcript at the new size
        self.input.setPlainText(draft)
        self.input.moveCursor(QTextCursor.MoveOperation.End)
        self.input.setFocus(Qt.FocusReason.OtherFocusReason)
        return True

    def _fit_composer_labels(self):
        # Reserve the composer margins, the action button and chip padding.
        budget = max(24, self.width() - 100 - self.send_btn.width())
        metrics = self._conn_chip.fontMetrics()
        conn, model = self._composer_labels
        conn = metrics.elidedText(conn, Qt.TextElideMode.ElideRight, min(150, budget // 2))
        self._conn_chip.setText(conn)
        # The model gets the rest of the row and elides in the middle: variants differ at the end.
        self._model_chip.setText(metrics.elidedText(
            model, Qt.TextElideMode.ElideMiddle, max(12, budget - metrics.horizontalAdvance(conn))))

    @staticmethod
    def _composer_style(border):
        return f"""
            QFrame#Composer {{
                background-color: {_SURFACE};
                border: 1px solid {border};
                border-radius: 12px;
            }}
        """

    def _flash_composer(self, message):
        """Red border + tooltip on the composer; the status line keeps reporting the running turn."""
        self._composer.setStyleSheet(self._composer_style(_DANGER))
        QToolTip.showText(
            self._composer.mapToGlobal(QPoint(8, -fs(11) - 30)), message, self._composer, self._composer.rect(), 2500)
        QTimer.singleShot(1200, self._unflash_composer)

    def _unflash_composer(self):
        try:
            self._composer.setStyleSheet(self._composer_style(_BORDER))
        except RuntimeError:  # dock closed meanwhile
            pass

    def _update_send_enabled(self):
        self.send_btn.setEnabled(bool(self.input.toPlainText().strip()))

    def _update_empty_state(self):
        """Show the first-run hint while the transcript has no messages."""
        problem = self._setup_problem
        self._empty_hint_label.setText(problem or QCoreApplication.translate(
            "ChatDock",
            "Describe what you need in plain language, for example:\n"
            "“Buffer the roads layer by 50 m and add the result to the map.”"
        ))
        self._empty_hint_btn.setVisible(bool(problem))
        self._place_empty_hint()

    def _place_empty_hint(self):
        rect = self.scroll.rect()
        self._empty_hint.setGeometry(rect)
        # A hint that does not fit (short dock, large text) would be cut mid-sentence: drop it.
        fits = self._empty_hint.heightForWidth(rect.width()) <= rect.height()
        self._empty_hint.setVisible(fits and self.transcript_layout.count() <= 1)
        self._empty_hint.raise_()

    def _refresh_setup_state(self):
        """Decide from the saved settings whether a send can work: an unconfigured dock must not say "Ready".

        Never goes through ``_get_backend()``: building the CLI backend probes binaries with a
        subprocess, and the plugin prewarms (network) every backend it builds. The key check is
        ``AgentBackend.validate``, which only reads settings and environment variables; a throwaway
        ApiBackend borrows it so the message is the one a send would show. CLI mode is assumed
        usable here and checked on send.
        """
        try:
            cfg = config_mod.Config()
            if cfg.get("connection_mode") in (config_mod.MODE_CLI_TOOL, config_mod.MODE_SUBSCRIPTION):
                problem = ""
            else:
                from ..backends.api_backend import ApiBackend
                problem = str(display_backend_feedback(ApiBackend(cfg, None, None).validate()) or "")
        except Exception:
            problem = ""  # unreadable settings report themselves on send
        self._setup_problem = problem
        self._update_empty_state()
        if self._worker is None and not self._status_spinning and not self._status_cancelled:
            self._set_idle_status()

    def _report_setup_problem(self, text, display):
        """A missing key or backend is the plugin's error, never something the user said."""
        self._setup_problem = str(display)
        self._set_idle_status()
        last = self._transcript_events[-1] if self._transcript_events else None
        if last != {"type": "error", "text": str(text)}:  # pressing Enter again must not stack copies
            self._add_error_message(text, display=display)
        self._update_empty_state()

    def _set_idle_status(self):
        if self._setup_problem:
            self._set_status(QCoreApplication.translate("ChatDock", "Not configured"), _WARN, icon="●")
        else:
            self._set_status(QCoreApplication.translate("ChatDock", "Ready"), _SUCCESS, icon="●")

    def _maybe_prewarm(self):
        """Fire prewarm in a daemon thread if the connection may have gone stale.

        Throttled to at most once every 120 s and never while streaming, so
        repeated calls (e.g. from key-press events) are essentially free.
        """
        if self._streaming:
            return
        now = time.monotonic()
        if now - self._last_prewarm_at <= 120.0:
            return
        self._last_prewarm_at = now

        def _prewarm():
            try:
                backend = self._get_backend()
                if backend is not None:
                    backend.prewarm()
            except Exception:  # nosec B110
                pass

        try:
            threading.Thread(
                target=_prewarm, name="agenticgis-prewarm", daemon=True
            ).start()
        except Exception:  # nosec B110
            pass

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_composer()
        self.input.setFocus(Qt.FocusReason.OtherFocusReason)
        self._maybe_prewarm()
        if self._show_startup_picker and not self._startup_picker_shown and self._session_store.had_existing_sessions:
            self._startup_picker_shown = True
            QTimer.singleShot(0, self._show_startup_session_picker)

    def closeEvent(self, event):
        self._stop_active_worker()
        self._status_timer.stop()
        self._stream_render_timer.stop()
        super().closeEvent(event)

    # ------------------------------------------------------------------ #
    def eventFilter(self, obj, event):
        if obj is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            # Keep transcript widget exactly as wide as the viewport so no
            # child widget can cause horizontal overflow or sideways scrolling.
            new_w = event.size().width()
            if self.transcript_widget.maximumWidth() != new_w or self.transcript_widget.minimumWidth() != new_w:
                self.transcript_widget.setFixedWidth(new_w)
            self._place_empty_hint()
            return False
        if obj is self._status_wrap and event.type() == QEvent.Type.Resize:
            self._fit_status()
            return False
        if event.type() == QEvent.Type.Wheel and obj is getattr(self, "_ask_overlay", None):
            # Let the user read the transcript behind a question.
            point = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            if not self._ask_card_frame.geometry().contains(self._ask_overlay.mapFromGlobal(point)):
                bar = self.scroll.verticalScrollBar()
                bar.setValue(bar.value() - (event.pixelDelta().y() or event.angleDelta().y()))
                return True
            return False
        if (obj is self.input.viewport() and event.type() == QEvent.Type.Resize
                and event.size().width() != event.oldSize().width()):
            self._resize_input()
        if obj is self.input and event.type() == QEvent.Type.KeyPress:
            self._maybe_prewarm()
            if event.key() == Qt.Key.Key_Escape:
                if event.isAutoRepeat():
                    return True
                return self._handle_escape()
            # macOS flags arrow keys with KeypadModifier, so ignore it when checking "no modifier".
            mods = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
            if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and mods == Qt.KeyboardModifier.NoModifier:
                if self._handle_prompt_history_key(event.key()):
                    return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if self._newline_modifier(event.modifiers()):
                    self.input.insertPlainText("\n")
                    self._resize_input()
                    return True
                if self._worker is not None:
                    # A turn is in progress — say so on the composer instead of silently
                    # swallowing the keystroke, and keep the typed text. The status line is
                    # left alone: it is the only place that shows what the turn is doing.
                    self._flash_composer(
                        QCoreApplication.translate("ChatDock", "Wait for the current turn to finish"))
                    return True
                self._on_send()
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        # Esc reaches here from any child that does not use it (transcript, buttons), so
        # "Stop (Esc)" works wherever the focus is inside the dock, not only in the input.
        if event.key() == Qt.Key.Key_Escape and not event.isAutoRepeat() and self._handle_escape():
            event.accept()
            return
        super().keyPressEvent(event)

    def _newline_modifier(self, modifiers):
        return bool(modifiers & (
            Qt.KeyboardModifier.ShiftModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.MetaModifier
            | Qt.KeyboardModifier.ControlModifier
        ))

    def _remember_prompt(self, message):
        message = message.strip() if isinstance(message, str) else ""
        if not message:
            return
        if self._prompt_history and self._prompt_history[-1] == message:
            self._prompt_history_index = None
            self._prompt_history_draft = ""
            return
        self._prompt_history.append(message)
        if len(self._prompt_history) > 100:
            self._prompt_history = self._prompt_history[-100:]
        self._prompt_history_index = None
        self._prompt_history_draft = ""

    def _handle_prompt_history_key(self, key):
        if not self._prompt_history:
            return False

        # Recall only from the first/last *visual* line, so the arrows still move the caret
        # inside a draft that wraps (or has several paragraphs).
        step = QTextCursor.MoveOperation.Up if key == Qt.Key.Key_Up else QTextCursor.MoveOperation.Down
        if QTextCursor(self.input.textCursor()).movePosition(step):
            return False
        index = self._prompt_history_index
        if index is not None and self.input.toPlainText() != self._prompt_history[index]:
            self._prompt_history_index = None  # an edited recall is a new draft: keep it reachable with Down

        if key == Qt.Key.Key_Up:
            if self._prompt_history_index is None:
                self._prompt_history_draft = self.input.toPlainText()
                self._prompt_history_index = len(self._prompt_history) - 1
            else:
                self._prompt_history_index = max(0, self._prompt_history_index - 1)
            self._set_input_text_from_history(self._prompt_history[self._prompt_history_index])
            return True

        if key == Qt.Key.Key_Down:
            if self._prompt_history_index is None:
                return False
            if self._prompt_history_index >= len(self._prompt_history) - 1:
                self._prompt_history_index = None
                self._set_input_text_from_history(self._prompt_history_draft)
                self._prompt_history_draft = ""
            else:
                self._prompt_history_index += 1
                self._set_input_text_from_history(self._prompt_history[self._prompt_history_index])
            return True

        return False

    def _set_input_text_from_history(self, text):
        self.input.setPlainText(text)
        self.input.moveCursor(QTextCursor.MoveOperation.End)
        self._resize_input()

    def _handle_escape(self):
        """Esc anywhere in the dock. Returns True when the key was used.

        An open question card owns the key (Esc cancels the question, not the run);
        otherwise a single Esc stops the running turn through the Stop button's handler.
        """
        if self._ask_user_card is not None:
            self._ask_user_card._on_cancel()
            return True
        if self._worker is None:
            return False
        self._on_stop()
        return True

    def _resize_input(self):
        if not hasattr(self, "input") or not hasattr(self, "_input_frame"):
            return
        document = self.input.document()
        if document.isEmpty():
            document = QTextDocument()
            document.setDefaultFont(self.input.font())
            document.setDocumentMargin(0)
            document.setPlainText(self.input.placeholderText())
            document.setTextWidth(self.input.viewport().width())
        # Cap at six whole lines of the current font, so the last visible line is never cut in half.
        max_h = 6 * math.ceil(QFontMetricsF(self.input.font()).lineSpacing()) + 2
        input_h, frame_h, top = input_box_metrics(
            document.size().height(),
            self.input.fontMetrics().lineSpacing(),
            min_h=self._input_min_h, max_h=max_h,
            frame_min_h=self._input_frame_min_h,
            frame_max_h=max_h + 10,
        )
        self.input.setViewportMargins(0, top, 0, 0)
        self.input.setFixedHeight(input_h)
        self._input_frame.setFixedHeight(frame_h)

    def _scroll_to_bottom(self):
        try:
            self._programmatic_scroll = True
            vs = self.scroll.verticalScrollBar()
            vs.setValue(vs.maximum())
            self._programmatic_scroll = False
        except RuntimeError:
            self._programmatic_scroll = False

    def _scroll_to_bottom_after_layout(self):
        """Keep following the bottom while freshly added content is laid out.

        The scroll range grows in steps after a widget is added (text first, then tables and
        footers), so for a short while every range change scrolls again (see
        _on_scroll_range_changed); the timer covers content that fits without a range change.
        A user who scrolled up is left where they are.
        """
        self._follow_layout_until = time.monotonic() + 0.4
        QTimer.singleShot(150, self._maybe_scroll_to_bottom)

    def _on_scroll_range_changed(self, *_):
        # Layout runs after the code that added or streamed content, so scrolling there lands one
        # frame short. Following the range itself is what ends at the real bottom.
        if self._worker is not None or time.monotonic() < self._follow_layout_until:
            self._maybe_scroll_to_bottom()

    def _on_scroll_changed(self, value):
        """Remember whether the user has scrolled up; auto-scroll then leaves the view alone.

        Tracked all the time, so the answer survives the end of a turn (the final render still
        grows after DONE). One wheel notch is enough. Sending a message, or new content while
        idle, scrolls to the bottom regardless and clears it.
        """
        if self._programmatic_scroll:
            return
        vs = self.scroll.verticalScrollBar()
        self._scroll_locked = vs.maximum() > 0 and value < vs.maximum() - 24

    def _maybe_scroll_to_bottom(self):
        """Scroll to bottom only if the user has not manually scrolled up."""
        if not self._scroll_locked:
            self._scroll_to_bottom()

    def _add_widget(self, widget):
        """Insert widget above the trailing stretch, then scroll to bottom
        once the layout has expanded the scroll range to include it."""
        self.transcript_layout.insertWidget(self.transcript_layout.count() - 1, widget)
        self._empty_hint.hide()
        if self._worker is None:
            # Idle: this is the user's own message, an error or a restore, so always show it.
            # During a turn the view only follows while the user is at the bottom.
            self._scroll_locked = False
            self._scroll_to_bottom()
        self._scroll_to_bottom_after_layout()

    def _record_transcript_event(self, event):
        if self._restoring_transcript:
            return
        self._transcript_events.append(dict(event))
        self._save_current_session()

    def _ensure_current_turn_event(self):
        if self._restoring_transcript:
            return None
        if self._current_turn_event is None:
            self._current_turn_event = {
                "type": "agent_turn",
                "thinking": "",
                "tools": [],
                "text": "",
            }
        return self._current_turn_event

    def _finalize_current_turn_event(self):
        if self._restoring_transcript or self._current_turn_event is None:
            self._current_turn_event = None
            return
        event = self._current_turn_event
        has_text = bool(event.get("text"))
        has_thinking = bool(event.get("thinking"))
        has_tools = bool(event.get("tools"))
        has_files = bool(event.get("files"))
        has_visuals = bool(event.get("visuals"))
        has_outcome = bool(event.get("decision") or event.get("stopped"))
        if has_text or has_thinking or has_tools or has_files or has_visuals or has_outcome:
            self._transcript_events.append(dict(event))
            self._save_current_session()
        self._current_turn_event = None

    # -- High-level adders ---------------------------------------------- #
    def _add_user_message(self, text: str, *, display=None):
        self._add_widget(MessageContainer(text if display is None else display, sender_name="You", is_user=True))
        self._record_transcript_event({"type": "user", "text": text})

    def _get_or_create_agent_turn(self) -> AgentTurnBubble:
        """Return the active AgentTurnBubble, creating and adding one if needed."""
        if self._current_agent_turn is None:
            self._hide_typing()
            self._current_agent_turn = self._add_agent_turn_widget()
            self._thinking_started = False
            self._ensure_current_turn_event()
        return self._current_agent_turn

    def _add_agent_turn_widget(self):
        container = QWidget()
        container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        vl = QVBoxLayout(container)
        vl.setContentsMargins(16, 0, 16, 0)
        vl.setSpacing(0)
        turn = AgentTurnBubble()
        vl.addWidget(turn)
        self._add_widget(container)
        return turn

    def _add_visual(self, kind, widget, data):
        """Embed a chart/stats/gif inside the current agent turn bubble.

        Recorded inside the turn event (like download cards) so a restored
        session keeps the visual in the same bubble instead of spawning a new
        standalone one.
        """
        turn = self._get_or_create_agent_turn()
        turn.add_visual(widget)
        self._maybe_scroll_to_bottom()
        turn_event = self._ensure_current_turn_event()
        if turn_event is not None:
            turn_event.setdefault("visuals", []).append(
                {"kind": kind, "data": dict(data or {})}
            )

    def _add_chart(self, chart_data):
        self._add_visual("chart", ChartWidget(chart_data), chart_data)

    def _add_stats(self, stats_data):
        self._add_visual("stats", StatsWidget(stats_data), stats_data)

    def _add_gif(self, data):
        self._add_visual("gif", GifWidget(data), data)

    def _wrap_with_bubble_margins(self, widget):
        """Wrap an inline widget with the same side margins as agent turn
        bubbles (see _add_agent_turn_widget) so it aligns with the chat.

        Only used when restoring legacy standalone ``file`` transcript events
        (sessions saved before download cards moved inside the turn bubble).
        """
        container = QWidget()
        container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        vl = QVBoxLayout(container)
        vl.setContentsMargins(16, 0, 16, 0)
        vl.setSpacing(0)
        vl.addWidget(widget)
        return container

    def _add_file(self, data):
        """Embed a download card inside the current agent turn bubble."""
        turn = self._get_or_create_agent_turn()
        turn.add_file(DownloadWidget(data))
        self._maybe_scroll_to_bottom()
        turn_event = self._ensure_current_turn_event()
        if turn_event is not None:
            turn_event.setdefault("files", []).append(dict(data or {}))

    def _add_compaction_notice(self):
        w = QLabel(QCoreApplication.translate("ChatDock", "Earlier messages were summarised to save context"))
        w.setAlignment(Qt.AlignmentFlag.AlignCenter)
        w.setWordWrap(True)
        w.setFont(ui_font(11))
        w.setStyleSheet(
            f"color:{_TEXT_4}; font-size:{fs(11)}px; padding:4px 0; background:transparent;"
        )
        self._add_widget(w)
        self._record_transcript_event({"type": "compaction"})

    def _add_error_message(self, text, *, display=None):
        msg = str((text if display is None else display) or "")  # the bubble escapes its own text
        self._add_widget(MessageContainer(msg, is_user=False, is_error=True))
        self._record_transcript_event({"type": "error", "text": str(text or "")})

    def _restore_transcript(self, events):
        self._restoring_transcript = True
        self._clear_live_ui()
        self._pending_restore_events = list(events or [])
        # Up/Down recall this session's earlier prompts, also after a restart.
        self._prompt_history = []
        for event in self._pending_restore_events:
            if isinstance(event, dict) and event.get("type") == "user":
                self._remember_prompt(event.get("text", ""))
        self._restore_index = 0
        self._restore_transcript_batch()

    def _restore_transcript_batch(self):
        batch_size = 20
        self.transcript_widget.setUpdatesEnabled(False)
        try:
            for _ in range(batch_size):
                if self._restore_index >= len(self._pending_restore_events):
                    self._finish_restore()
                    return
                event = self._pending_restore_events[self._restore_index]
                self._restore_index += 1
                etype = event.get("type") if isinstance(event, dict) else None
                if etype == "user":
                    self._add_widget(MessageContainer(event.get("text", ""), sender_name="You", is_user=True))
                elif etype == "agent_turn":
                    self._restore_agent_turn(event)
                elif etype == "chart":
                    self._add_widget(ChartWidget(event.get("data") or {}))
                elif etype == "stats":
                    self._add_widget(StatsWidget(event.get("data") or {}))
                elif etype == "gif":
                    self._add_widget(GifWidget(event.get("data") or {}))
                elif etype == "file":
                    self._add_widget(
                        self._wrap_with_bubble_margins(DownloadWidget(event.get("data") or {}))
                    )
                elif etype == "error":
                    self._add_widget(MessageContainer(str(event.get("text", "")), is_user=False, is_error=True))
                elif etype == "compaction":
                    self._add_compaction_notice()
        finally:
            self.transcript_widget.setUpdatesEnabled(True)
        QTimer.singleShot(0, self._restore_transcript_batch)

    def _finish_restore(self):
        self._restoring_transcript = False
        self._typing_widget = None
        self._current_agent_turn = None
        self._current_tool_row = None
        self._current_turn_event = None
        self._pending_tool = None
        self._streaming = False

    def _restore_agent_turn(self, event):
        turn = self._add_agent_turn_widget()
        thinking = event.get("thinking", "")
        if thinking:
            turn.add_thinking_block()
            turn.set_thinking_text(thinking)
        for tool in event.get("tools") or []:
            item = turn.add_tool(tool.get("name", "tool"), tool.get("input") or {})
            if "result" in tool:
                item.set_result(
                    str(tool.get("result", "")), bool(tool.get("is_error", False)),
                    is_cancelled=bool(tool.get("cancelled", False)),  # key absent in older sessions
                )
        for fdata in event.get("files") or []:
            turn.add_file(DownloadWidget(fdata or {}))
        text = event.get("text", "")
        if text:
            turn.finalize_text(text)
        for visual in event.get("visuals") or []:
            widget = self._build_visual_widget(
                visual.get("kind"), visual.get("data") or {}
            )
            if widget is not None:
                turn.add_visual(widget)
        turn.finalize()
        decision = event.get("decision")  # absent in sessions saved by older versions
        if isinstance(decision, dict):
            self._show_turn_decision(turn, decision)
        if event.get("stopped"):  # absent in sessions saved by older versions
            turn.mark_stopped()
        if text:  # sessions saved before footers existed simply have no meta
            turn.set_footer(event.get("model") or "", event.get("elapsed") or "")

    def _build_visual_widget(self, kind, data):
        if kind == "chart":
            return ChartWidget(data)
        if kind == "stats":
            return StatsWidget(data)
        if kind == "gif":
            return GifWidget(data)
        return None

    # -- Typing indicator ----------------------------------------------- #
    def _show_typing(self):
        if self._typing_widget is None:
            self._typing_widget = TypingIndicator("Working")
            self._add_widget(self._typing_widget)

    def _hide_typing(self):
        if self._typing_widget is not None:
            self._typing_widget.stop()
            self._typing_widget.deleteLater()
            self._typing_widget = None

    def _set_status(
        self, text: str, color: str = _TEXT_3, *, spinning: bool = False, icon: str = "", cancelled: bool = False
    ):
        """Render top-left status with the same CLI spinner language as the turn."""
        if (text or "") != self._status_text:
            self._status_started_at = time.monotonic()
        self._status_text = text or ""
        self._status_cancelled = cancelled
        self._status_color = color
        self._status_icon = icon
        self._status_spinning = spinning
        if spinning:
            if not self._status_timer.isActive():
                self._status_timer.start()
        else:
            self._status_timer.stop()
        self._render_status()

    def _tick_status(self):
        self._status_phase = (self._status_phase + 1) % len(_SPINNER_FRAMES)
        self._render_status()

    def _render_status(self):
        if self._status_spinning:
            mark = _SPINNER_FRAMES[self._status_phase]
        else:
            mark = self._status_icon or "·"
        status_text = self._status_text
        if self._status_spinning:
            seconds = int(time.monotonic() - self._status_started_at)
            if seconds >= 60:
                status_text = f"{status_text} · {seconds // 60}m {seconds % 60}s"
            elif seconds >= 1:
                status_text = f"{status_text} · {seconds}s"
        session_name = self._status_session_name or self._default_session_title
        # The mark alone is too small to carry a warning, so the state text takes the colour too.
        state_color = self._status_color if self._status_color in (_WARN, _DANGER) else _TEXT_3
        mark_px = fs(15) if self._status_spinning else fs(12)
        try:
            self._status_mark.setText(
                f"<span style='color:{self._status_color};font-size:{mark_px}px;'>{html.escape(mark)}</span>"
            )
            self.status.setText(session_name)
            self._status_state.setText(status_text)
            self._status_state.set_color(state_color)
            self._status_wrap.setToolTip("\n".join((
                QCoreApplication.translate("ChatDock", "Active session: {name}").format(name=session_name),
                self._status_text,
            )))
            self._fit_status()
        except RuntimeError:
            pass

    def _fit_status(self):
        """Share the status width: what the agent is doing wins over the session name.

        Busy, warning and error states keep their natural width and the name elides into what
        is left. When idle the dot already says "ready", so the name goes first instead.
        """
        row = self._status_wrap.layout()
        margins = row.contentsMargins()
        room = self._status_wrap.width() - margins.left() - margins.right() - self._status_mark.width() - row.spacing()
        sep = self._status_sep.sizeHint().width() + 2 * row.spacing()
        name_w, state_w = self.status.natural_width(), self._status_state.natural_width()
        if self._status_spinning or self._status_color in (_WARN, _DANGER):
            state_w = max(0, min(state_w, room))
            name_w = min(name_w, room - state_w - sep)
        else:
            name_w = max(0, min(name_w, room))
            if name_w < fs(28):
                state_w = state_w if state_w <= room else 0  # no room for a name: at least say "Ready"
            elif room - name_w - sep < state_w:
                state_w = 0
        show_name = name_w >= fs(28)  # less than that is only an ellipsis; the tooltip has the name
        self.status.setVisible(show_name)
        self._status_state.setVisible(state_w > 0)
        self._status_sep.setVisible(show_name and state_w > 0)
        if show_name:
            self.status.setFixedWidth(name_w)
        self._status_state.setFixedWidth(state_w)

    # ------------------------------------------------------------------ #
    def _emit_ask_user_threadsafe(self, question, options, allow_free_text, request):
        """Called by the toolkit from worker threads to surface a question."""
        self._ask_user_signal.emit(question, options, allow_free_text, request)

    def _show_toolkit_ask_user(self, question, options, allow_free_text, request):
        if self._toolkit.is_pending_ask_user(request):
            self._dismiss_ask_user_card()
            self._show_ask_user(question, options, allow_free_text, request=request)

    def _show_ask_user(self, question, options, allow_free_text, *, request=None):
        """Build and show the AskUserCard as a modal-style popover.

        Renders a translucent backdrop over the entire chat body, with
        a centered card on top. The user cannot miss it — it lives in
        the middle of their attention, not in some strip near the
        input they have to hunt for.

        The overlay is a child widget of the dock's main container so
        it floats above the transcript. It is created once and shown /
        hidden as needed; the card inside is rebuilt per question.
        """
        if self._ask_user_card is not None:
            return
        self._hide_typing()
        self._ask_user_payload = None

        # ── Backdrop + card overlay ──────────────────────────────────────
        if not hasattr(self, "_ask_overlay") or self._ask_overlay is None:
            from qgis.PyQt.QtWidgets import QWidget as _QW
            self._ask_overlay = _QW(self)
            # Translucent dark backdrop — dims the chat behind the
            # card. The card itself is a separate child widget we
            # center on top.
            # Scoped: a selector-less rule would also paint the card's labels and the scrollbar.
            self._ask_overlay.setObjectName("AskUserBackdrop")
            self._ask_overlay.setStyleSheet("QWidget#AskUserBackdrop { background-color: rgba(0, 0, 0, 140); }")
            self._ask_overlay.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            # Make sure the overlay never grabs focus away from the
            # card's buttons — the card's child buttons must be
            # clickable.
            self._ask_overlay.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._ask_overlay.installEventFilter(self)

            self._ask_card_frame = _QW(self._ask_overlay)
            # Transparent positioning frame. AskUserCard owns the actual
            # surface so we do not render a card inside another card.
            self._ask_card_frame.setObjectName("AskUserOverlayCard")
            self._ask_card_frame.setStyleSheet("""
                QWidget#AskUserOverlayCard {
                    background-color: transparent;
                    border: none;
                }
            """)
            from qgis.PyQt.QtWidgets import QVBoxLayout as _QV
            card_layout = _QV(self._ask_card_frame)
            card_layout.setContentsMargins(0, 0, 0, 0)
            card_layout.setSpacing(0)
            # The actual AskUserCard (with question + buttons) goes here
            self._ask_card_layout = card_layout
            # A scroll area wraps the card so a long question scrolls instead
            # of overflowing and clipping the header/options.
            from qgis.PyQt.QtWidgets import QScrollArea as _QSA
            scroll = _QSA(self._ask_card_frame)
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
            # On the bar itself: set on the scroll area, these rules did not reach it (it stayed
            # a 19 px native bar until some ancestor's sheet was set again).
            scroll.verticalScrollBar().setStyleSheet(f"""
                QScrollBar:vertical {{ background: transparent; width: 6px; margin: 4px 2px 4px 0; }}
                QScrollBar::handle:vertical {{ background: {_TEXT_4}; border-radius: 3px; min-height: 30px; }}
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
            """)
            scroll.viewport().setStyleSheet("background: transparent;")
            card_layout.addWidget(scroll)
            self._ask_scroll = scroll
        # Build the actual interactive card
        card = AskUserCard(
            question, options, allow_free_text=allow_free_text, parent=self._ask_card_frame,
            trusted_presentation=request is not None,
        )
        card.submitted.connect(
            lambda payload: self._resolve_ask_user(payload, request=request)
            if self._ask_user_card is card else None
        )
        self._ask_scroll.setWidget(card)
        self._ask_card = card

        # Position the overlay to cover the dock's viewport area. We
        # use the dock widget's rect, accounting for the top-bar height
        # so the overlay doesn't sit on top of the status bar.
        self._ask_overlay.setGeometry(self._overlay_rect())
        self._position_ask_card()
        self._ask_overlay.show()
        self._ask_overlay.raise_()
        # No answer is pre-selected: Tab / arrow keys move to the options, Esc cancels.
        card.focus_default()
        self._ask_user_card = card
        self._ask_user_request = request
        self._ask_user_question = str(question or "")
        self._set_status(QCoreApplication.translate("ChatDock", "Awaiting input"), _WARN, spinning=True)

    def _resolve_ask_user(self, payload, *, request=None):
        """User picked an option or typed a reply; close the card and unblock."""
        if request is not None and not self._toolkit.is_pending_ask_user(request):
            # Timed out or stopped while the card was still up: the click answers nothing.
            self._dismiss_ask_user_card()
            return
        self._ask_user_payload = payload
        label = payload.get("choice")
        if self._ask_user_card is not None:
            label = self._ask_user_card.display_choice(label)
        # What the answer was about. Permission prompts list their targets on further lines.
        about = self._ask_user_question.strip().split("\n", 1)[0].strip()
        self._dismiss_ask_user_card()
        cancelled = bool(payload.get("cancelled", False))
        chosen_text = label or payload.get("free_text")
        if chosen_text:
            if about:
                chosen_text = f"{chosen_text} — {about if len(about) <= 160 else about[:159] + '…'}"
            self._record_user_decision({"text": str(chosen_text)})
        elif cancelled:
            self._record_user_decision({"cancelled": True})
        if self._worker is not None:
            # The turn goes on after an answer or a refusal; "Ready"/"Cancelled" would be wrong.
            self._set_status(QCoreApplication.translate("ChatDock", "Thinking"), _TEXT_3, spinning=True)
        elif cancelled:
            self._set_status(QCoreApplication.translate("ChatDock", "Cancelled"), _WARN, icon="—", cancelled=True)
        else:
            self._set_idle_status()
        if request is not None:
            self._toolkit._resolve_ask_user(payload, request=request)

    def _on_ask_user_expired(self, request):
        """A toolkit prompt timed out unanswered: take the card down and say that nothing was allowed."""
        if self._ask_user_card is None or request is not self._ask_user_request:
            return
        self._dismiss_ask_user_card()
        self._record_user_decision({"expired": True})
        if self._worker is not None:
            self._set_status(QCoreApplication.translate("ChatDock", "Thinking"), _TEXT_3, spinning=True)
        else:
            self._set_status(QCoreApplication.translate("ChatDock", "Question expired"), _WARN, icon="!")

    def _record_user_decision(self, decision):
        """Show the outcome of a question on the live turn and keep it with the saved turn."""
        try:
            self._show_turn_decision(self._get_or_create_agent_turn(), decision)
        except Exception:  # nosec B110
            pass
        turn_event = self._ensure_current_turn_event()
        if turn_event is not None:
            turn_event["decision"] = dict(decision)
            if self._worker is None:
                # Asked outside a chat turn (external MCP client): no DONE will come to save it.
                self._finalize_current_turn_event()

    @staticmethod
    def _show_turn_decision(turn, decision):
        if decision.get("expired"):
            turn._show_user_decision(
                QCoreApplication.translate("ChatDock", "Question expired — nothing was allowed"))
        elif decision.get("cancelled"):
            turn.set_user_decision(cancelled=True)
        elif decision.get("text"):
            turn.set_user_decision(str(decision["text"]))

    def _dismiss_ask_user_card(self):
        # Tear down the overlay + card so the chat becomes interactive
        # again. We keep the overlay widget itself (cheap) but hide it
        # and clear the inner card so the next question rebuilds clean.
        # Detach the card from the scroll area first so the next ask starts
        # fresh, but keep the reusable scroll area in the layout.
        focus = QApplication.focusWidget()
        # Only take focus back if it was ours: an expiry must not pull it out of another panel.
        return_focus = self._ask_user_card is not None and (focus is None or self.isAncestorOf(focus))
        if hasattr(self, "_ask_scroll") and self._ask_scroll is not None:
            old = self._ask_scroll.takeWidget()
            if old is not None:
                old.deleteLater()
        self._ask_user_card = None
        self._ask_user_request = None
        self._ask_user_question = ""
        self._ask_card = None
        if hasattr(self, "_ask_overlay") and self._ask_overlay is not None:
            self._ask_overlay.hide()
        if return_focus:
            # Otherwise focus lands on "Settings" and the next Space opens it.
            self.input.setFocus(Qt.FocusReason.OtherFocusReason)

    def _overlay_rect(self):
        """Return the rect for the ask_user overlay.

        Covers the chat body and input area, but skips the top status
        bar. Coordinates are in the parent (dock widget) frame.
        """
        rect = self.rect()
        # Exclude the top status bar + hairline divider. The divider widget
        # is the last row of the top bar; its bottom edge in dock-local
        # coordinates is where the scrollable transcript begins.
        top_offset = 0
        divider = getattr(self, "_top_bar_divider", None)
        if divider is not None:
            try:
                bottom = divider.mapTo(self, divider.rect().bottomLeft()).y()
                if 0 < bottom < rect.height():
                    top_offset = bottom
            except RuntimeError:
                pass
        return rect.adjusted(0, top_offset, 0, 0)

    def _position_ask_card(self):
        if not hasattr(self, "_ask_overlay") or self._ask_overlay is None:
            return
        if not hasattr(self, "_ask_card_frame") or self._ask_card_frame is None:
            return
        ov = self._ask_overlay.geometry()
        available_w = max(280, ov.width() - 32)
        card_w = min(560, available_w)
        self._ask_card_frame.setFixedWidth(card_w)
        # Content height at this width. fit_height caps the question (it scrolls on its own) so
        # the options stay visible; only when even that does not fit does the outer area scroll.
        card = getattr(self, "_ask_card", None)
        available_h = max(240, ov.height() - 32)
        if card is not None:
            content_h = card.fit_height(card_w, available_h)
        else:
            content_h = self._ask_card_frame.sizeHint().height()
        # A QScrollArea that once showed its bar measures the card at the narrower width and
        # keeps the bar for good, so only allow the bar when it is really needed.
        self._ask_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff if content_h <= available_h
            else Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        card_h = min(max(content_h, 240), available_h)
        # Overlay-local coordinates (the frame is its child). Anchored to the bottom, so as much
        # of the transcript as possible stays readable above the card.
        cx = (ov.width() - card_w) // 2
        cy = max(0, ov.height() - card_h - 16)
        self._ask_card_frame.setGeometry(cx, cy, card_w, card_h)

    def resizeEvent(self, event):
        if hasattr(self, "_top_bar_layout"):
            controls_width = sum(
                max(btn.sizeHint().width(), btn.minimumWidth()) for btn in (self._settings_btn, self._session_btn))
            # Stack once the buttons no longer fit on one row, or leave the status too little
            # room to say what the agent is doing (large text, long translations).
            stacked = self.width() < controls_width + 34 + fs(60)
            direction = QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight
            self._top_bar_layout.setDirection(direction)
            self._top_bar_controls.setDirection(direction)
        if hasattr(self, "_composer_labels"):
            self._fit_composer_labels()
        # Keep the ask_user overlay sized to the dock if it's visible.
        if hasattr(self, "_ask_overlay") and self._ask_overlay is not None and self._ask_overlay.isVisible():
            self._ask_overlay.setGeometry(self._overlay_rect())
            self._position_ask_card()
        super().resizeEvent(event)

    # ------------------------------------------------------------------ #
    def _show_session_popup(self):
        popup = SessionPopup(
            self._session_store.list_sessions(),
            self._active_session_id,
            on_open=self._switch_to_session,
            on_new=self._new_session_from_menu,
            on_rename=self._rename_session,
            on_delete=self._delete_session,
            format_size=self._format_session_size,
            parent=self,
        )
        popup.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        popup.show_below(self._session_btn, max(260, min(380, self.width() - 16)))

    def _show_startup_session_picker(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(QCoreApplication.translate("ChatDock", "Chat sessions"))
        dialog.setModal(True)
        dialog.setMinimumWidth(420)
        dialog.setStyleSheet(self._session_dialog_style())
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(0)

        card, card_layout = self._session_dialog_card(
            QCoreApplication.translate("ChatDock", "Choose a chat session"),
            QCoreApplication.translate("ChatDock", "Continue or start fresh"),
        )
        layout.addWidget(card)

        active = self._session_store.active_session()
        name = active.get("name") or self._default_session_title
        if len(name) > 40:
            name = name[:39] + "…"
        when = format_relative_time(active.get("updated_at"))
        if when:
            label = QCoreApplication.translate("ChatDock", "Continue “{name}” ({when})").format(name=name, when=when)
        else:
            label = QCoreApplication.translate("ChatDock", "Continue “{name}”").format(name=name)
        previous = QPushButton(label)
        sessions = QPushButton(QCoreApplication.translate("ChatDock", "Session list"))
        new_session = QPushButton(QCoreApplication.translate("ChatDock", "New session"))
        for button, role in ((previous, "wide"), (sessions, "secondary"), (new_session, "secondary")):
            button.setMinimumHeight(34)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(self._session_dialog_button_style(role))
            card_layout.addWidget(button)

        previous.clicked.connect(lambda: (dialog.accept(), self._switch_to_session(
            self._session_store.active_session()["id"])))
        sessions.clicked.connect(lambda: (dialog.accept(), self._show_session_popup()))
        new_session.clicked.connect(lambda: (dialog.accept(), self._new_session_from_menu()))
        dialog.exec()

    def _session_dialog_style(self):
        return f"""
            QDialog {{
                background-color: {_CANVAS};
                color: {_TEXT};
            }}
            QLabel {{
                background: transparent;
                border: none;
            }}
        """

    def _session_dialog_card(self, title, subtitle=""):
        card = QFrame()
        card.setObjectName("SessionDialogCard")
        card.setStyleSheet(f"""
            QFrame#SessionDialogCard {{
                background-color: {_SURFACE};
                border: 1px solid {_BORDER};
                border-radius: 12px;
            }}
        """)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(8)
        header = QLabel(title)
        header.setFont(ui_font(14, QFont.Weight.DemiBold))
        header.setStyleSheet(f"color:{_TEXT}; font-size:{fs(14)}px; font-weight:600;")
        header_row.addWidget(header)
        header_row.addStretch(1)
        layout.addLayout(header_row)

        if subtitle:
            desc = QLabel(subtitle)
            desc.setWordWrap(True)
            desc.setFont(ui_font(12))
            desc.setStyleSheet(f"color:{_TEXT_3}; font-size:{fs(12)}px;")
            layout.addWidget(desc)
        return card, layout

    def _build_session_name_dialog(self, title, current="", warning="", confirm_label=""):
        dialog = QDialog(self)
        dialog.setObjectName("SessionNameDialog")
        dialog.setWindowTitle(title)
        dialog.setModal(True)
        dialog.setMinimumWidth(420)
        dialog.setStyleSheet(self._session_dialog_style())

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(0)

        card, card_layout = self._session_dialog_card(
            title, QCoreApplication.translate("ChatDock", "Name this chat session")
        )
        layout.addWidget(card)

        field = QLineEdit(current or "")
        field.setObjectName("SessionNameField")
        field.setMinimumHeight(36)
        field.setFont(ui_font(13))
        field.setPlaceholderText(self._default_session_title)
        field.setStyleSheet(f"""
            QLineEdit {{
                background-color: {_SURFACE_2};
                color: {_TEXT};
                border: 1px solid {_TEXT_4};
                border-radius: 6px;
                padding: 6px 10px;
                font-size: {fs(13)}px;
                selection-background-color: {_BLUE};
            }}
            QLineEdit:focus {{
                border-color: {_BLUE};
            }}
        """)
        card_layout.addWidget(field)
        if warning:
            note = QLabel(warning)
            note.setObjectName("SessionNameWarning")
            note.setTextFormat(Qt.TextFormat.PlainText)
            note.setWordWrap(True)
            note.setFont(ui_font(12))
            note.setStyleSheet(f"color:{_DANGER}; font-size:{fs(12)}px;")
            card_layout.addWidget(note)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        actions.addStretch(1)
        cancel = QPushButton(QCoreApplication.translate("ChatDock", "Cancel"))
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setMinimumHeight(32)
        cancel.setMinimumWidth(72)
        cancel.setStyleSheet(self._session_dialog_button_style("secondary"))
        confirm = QPushButton(confirm_label or QCoreApplication.translate("ChatDock", "Save"))
        confirm.setCursor(Qt.CursorShape.PointingHandCursor)
        confirm.setMinimumHeight(32)
        confirm.setMinimumWidth(72)
        confirm.setStyleSheet(self._session_dialog_button_style("danger" if warning else "wide"))
        cancel.clicked.connect(dialog.reject)
        confirm.clicked.connect(dialog.accept)
        field.returnPressed.connect(dialog.accept)
        actions.addWidget(cancel)
        actions.addWidget(confirm)
        card_layout.addLayout(actions)
        field.setFocus(Qt.FocusReason.OtherFocusReason)
        field.selectAll()
        return dialog, field

    def _build_delete_session_dialog(self, session):
        name = (session or {}).get("name") or self._default_session_title
        dialog = QDialog(self)
        dialog.setObjectName("SessionDeleteDialog")
        dialog.setWindowTitle(QCoreApplication.translate("ChatDock", "Delete session"))
        dialog.setModal(True)
        dialog.setMinimumWidth(420)
        dialog.setStyleSheet(self._session_dialog_style())

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(0)

        card, card_layout = self._session_dialog_card(
            QCoreApplication.translate("ChatDock", "Delete session"),
            QCoreApplication.translate("ChatDock", "This permanently removes this chat and its history."),
        )
        layout.addWidget(card)

        row = QFrame(dialog)
        row.setObjectName("SessionListRow")
        row.setStyleSheet(self._session_row_style(active=True))
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(12, 9, 12, 9)
        row_layout.setSpacing(3)
        # One elided line (full name in the tooltip): a wrapped long name was cut off by the row.
        title = _ElidedLabel(_TEXT, ui_font(13, QFont.Weight.DemiBold))
        title.setText(name)
        title.setToolTip(name)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        meta = QLabel(QCoreApplication.translate("ChatDock", "Deletion cannot be undone"))
        meta.setFont(ui_font(12))
        meta.setStyleSheet(f"color:{_DANGER}; font-size:{fs(12)}px;")
        row_layout.addWidget(title)
        row_layout.addWidget(meta)
        card_layout.addWidget(row)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        actions.addStretch(1)
        cancel = QPushButton(QCoreApplication.translate("ChatDock", "Cancel"))
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setMinimumHeight(32)
        cancel.setMinimumWidth(72)
        cancel.setStyleSheet(self._session_dialog_button_style("secondary"))
        delete = QPushButton(QCoreApplication.translate("ChatDock", "Delete"))
        delete.setCursor(Qt.CursorShape.PointingHandCursor)
        delete.setMinimumHeight(32)
        delete.setMinimumWidth(72)
        delete.setStyleSheet(self._session_dialog_button_style("danger"))
        cancel.clicked.connect(dialog.reject)
        delete.clicked.connect(dialog.accept)
        actions.addWidget(cancel)
        actions.addWidget(delete)
        card_layout.addLayout(actions)
        return dialog

    def _confirm_delete_session(self, session):
        dialog = self._build_delete_session_dialog(session)
        try:
            return dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            dialog.deleteLater()

    def _session_dialog_button_style(self, role="secondary"):
        if role == "danger":
            bg = "#3a1f24"
            hover = "#4a252c"
            color = "#ffb3bc"
            border = "#4a2a30"
        elif role == "wide":
            bg = _ACCENT
            hover = _ACCENT_HOV
            color = _CANVAS
            border = _ACCENT
        else:
            bg = "transparent"
            hover = _SURFACE_2
            color = _TEXT_2
            border = _BORDER
        return f"""
            QPushButton {{
                background: {bg};
                color: {color};
                border: 1px solid {border};
                border-radius: 6px;
                padding: 6px 12px;
                font-size: {fs(12)}px;
                font-weight: 500;
                text-align: center;
            }}
            QPushButton:hover {{
                background: {hover};
            }}
            QPushButton:focus {{ border-color: {_BLUE}; }}
            QPushButton:disabled {{ background: {_BORDER}; color: {_TEXT_3}; border-color: {_BORDER}; }}
        """

    def _session_row_style(self, active=False):
        border = _BORDER if active else _BORDER_SOFT
        bg = _SURFACE_2 if active else _SURFACE
        return f"""
            QFrame#SessionListRow {{
                background-color: {bg};
                border: 1px solid {border};
                border-radius: 7px;
            }}
        """

    def _prompt_session_name(self, title, current="", warning="", confirm_label=""):
        dialog, field = self._build_session_name_dialog(title, current, warning, confirm_label)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        text = field.text()
        return text.strip() or self._default_session_title

    def _update_session_name_label(self):
        session = self._session_store.get_session(self._active_session_id)
        name = (session or {}).get("name") or self._default_session_title
        self._status_session_name = name
        if hasattr(self, "status"):
            self._render_status()

    def _new_session_from_menu(self):
        if not self._confirm_leave_running_task():  # before anything is created or evicted
            return
        warning = confirm_label = ""
        # Save first: it bumps this session's updated_at, which changes which session gets evicted.
        self._save_current_session(immediate=True)
        evict = getattr(self._session_store, "session_to_evict", lambda: None)()
        if evict is not None:
            # The store keeps a fixed number of sessions and would drop this one silently.
            warning = QCoreApplication.translate(
                "ChatDock", "Only 20 sessions are kept. Creating this one deletes the oldest: “{name}”."
            ).format(name=evict.get("name") or self._default_session_title)
            confirm_label = QCoreApplication.translate("ChatDock", "Create and delete")
        name = self._prompt_session_name(
            QCoreApplication.translate("ChatDock", "New session"), "", warning, confirm_label)
        if name is None:
            return
        session = self._session_store.create_session(name)
        if self._toolkit is not None:
            self._toolkit.reset_agent_state()
        self._switch_to_session(session["id"], save_current=False, confirm=False)

    def _rename_session(self, session_id):
        session = self._session_store.get_session(session_id)
        if session is None:
            return
        name = self._prompt_session_name(
            QCoreApplication.translate("ChatDock", "Rename session"), session.get("name", "")
        )
        if name is None:
            return
        self._session_store.rename_session(session_id, name)
        if session_id == self._active_session_id:
            self._update_session_name_label()

    def _delete_session(self, session_id):
        session = self._session_store.get_session(session_id)
        if session is None:
            return False
        if not self._confirm_delete_session(session):
            return False
        if session_id == self._active_session_id:
            self._stop_active_worker()
        fallback = self._session_store.delete_session(session_id, default_name=self._default_session_title)
        if session_id == self._active_session_id and fallback is not None:
            self._switch_to_session(fallback["id"], save_current=False)
        return True

    def _format_session_size(self, size_bytes):
        try:
            size = max(0, int(size_bytes or 0))
        except (TypeError, ValueError):
            size = 0
        units = ("B", "KB", "MB", "GB")
        value = float(size)
        unit = units[0]
        for unit in units:
            if value < 1024.0 or unit == units[-1]:
                break
            value /= 1024.0
        precision = 0 if unit == "B" or value >= 100 else 1 if value >= 10 else 2
        return f"{QLocale().toString(value, 'f', precision)} {unit}"

    def _stop_active_worker(self):
        if self._worker is None:
            return False
        self._stop_requested = True
        worker = self._worker
        # Finalize the partial turn and stop the render timer before
        # detaching, mirroring _on_stop.  Without this, a pending
        # _stream_render_timer can fire after cleanup and create a
        # spurious turn, and the old turn bubble keeps a streaming cursor.
        self._finish_streaming()
        if self._current_agent_turn is not None:
            self._mark_current_turn_stopped()
        self._stream_render_timer.stop()
        self._pending_stream_render = False
        self._current_feedback = None
        self._current_text = ""
        self._tool_progress_text = ""
        self._showing_tool_progress = False
        # Detach the worker first so any late ``finished_history`` signal is
        # ignored by ``_on_finished`` (it guards on ``worker is self._worker``)
        # and ``_on_worker_thread_finished`` clears ``self._worker`` only when
        # it still matches.  This lets us recover the UI even when a worker
        # thread is blocked/hung and never returns from ``run()``.
        self._worker = None
        worker.stop()
        if self._request_cancel is not None:
            try:
                self._request_cancel()
            except Exception:  # nosec B110
                pass
        if self._toolkit is not None:
            self._toolkit.cancel_pending_ask_user()
        self._dismiss_ask_user_card()
        self._reset_run_ui()
        return True

    def _mark_current_turn_stopped(self):
        """Label the live turn "— Stopped —", keep Copy/Save for its partial answer, and save both."""
        try:
            self._current_agent_turn.mark_stopped()
        except Exception:  # nosec B110
            pass
        self._add_turn_footer()  # hides itself when the turn has no text
        turn_event = self._ensure_current_turn_event()
        if turn_event is not None:
            turn_event["stopped"] = True
        self._finalize_current_turn_event()
        self._current_agent_turn = None

    def _save_current_session(self, immediate=False):
        if not self._active_session_id:
            return
        if immediate:
            # Flush any pending scheduled save first, then write current state
            # directly so the saved snapshot is always fresh (not a stale snapshot
            # from the last schedule_save call, which may predate the latest
            # session_id or history update).
            self._session_store.flush_save()
            self._session_store.save_session(
                self._active_session_id,
                backend_history=list(self._history),
                transcript_events=list(self._transcript_events),
                backend_state=self._export_backend_state(),
            )
        else:
            self._session_store.schedule_save(
                self._active_session_id,
                backend_history=list(self._history),
                transcript_events=list(self._transcript_events),
                backend_state=self._export_backend_state(),
            )

    def _export_backend_state(self):
        try:
            backend = self._get_backend()
        except Exception:
            backend = None
        if backend is None or not hasattr(backend, "export_session_state"):
            return {}
        try:
            return backend.export_session_state() or {}
        except Exception:
            return {}

    def _import_backend_state(self, state):
        try:
            backend = self._get_backend()
        except Exception:
            backend = None
        if backend is None or not hasattr(backend, "import_session_state"):
            return
        try:
            backend.import_session_state(state or {})
        except Exception:  # nosec B110
            pass

    def _restore_active_session(self):
        session = self._session_store.active_session()
        self._active_session_id = session["id"]
        self._history = list(session.get("backend_history") or [])
        self._transcript_events = list(session.get("transcript_events") or [])
        self._import_backend_state(session.get("backend_state") or {})
        self._restore_transcript(self._transcript_events)
        self._update_session_name_label()

    def _build_leave_task_dialog(self):
        """Same dark dialog as "Delete session"; the default button keeps the task running."""
        dialog = QDialog(self)
        dialog.setObjectName("SessionSwitchDialog")
        dialog.setWindowTitle(QCoreApplication.translate("ChatDock", "Task still running"))
        dialog.setModal(True)
        dialog.setMinimumWidth(420)
        dialog.setStyleSheet(self._session_dialog_style())
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(0)
        card, card_layout = self._session_dialog_card(
            QCoreApplication.translate("ChatDock", "Task still running"),
            QCoreApplication.translate(
                "ChatDock", "Leaving this session stops the task. What it has done so far is kept."),
        )
        layout.addWidget(card)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        actions.addStretch(1)
        stay = QPushButton(QCoreApplication.translate("ChatDock", "Keep running"))
        leave = QPushButton(QCoreApplication.translate("ChatDock", "Stop and switch"))
        for button, role in ((stay, "wide"), (leave, "danger")):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumHeight(32)
            button.setMinimumWidth(72)
            button.setStyleSheet(self._session_dialog_button_style(role))
            actions.addWidget(button)
        leave.setAutoDefault(False)
        stay.setDefault(True)
        stay.setFocus(Qt.FocusReason.OtherFocusReason)
        stay.clicked.connect(dialog.reject)
        leave.clicked.connect(dialog.accept)
        card_layout.addLayout(actions)
        return dialog

    def _confirm_leave_running_task(self):
        """True when no task is running or the user chose to stop it."""
        if self._worker is None:
            return True
        dialog = self._build_leave_task_dialog()
        try:
            return dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            dialog.deleteLater()

    def _switch_to_session(self, session_id, save_current=True, confirm=True):
        if session_id == self._active_session_id:
            # Already here (popup row, "Continue …" at startup): nothing to stop, deny or reload.
            return True
        if confirm and not self._confirm_leave_running_task():
            return False
        if save_current and session_id != self._active_session_id:
            self._save_current_session(immediate=True)
        self._stop_active_worker()
        self._reset_run_ui()
        if not self._session_store.set_active_session(session_id):
            return False
        session = self._session_store.get_session(session_id)
        if session is None:
            return False
        if self._toolkit is not None and session_id != self._active_session_id:
            self._toolkit.clear_session_approvals()
        self._active_session_id = session_id
        self._history = list(session.get("backend_history") or [])
        self._history_generation += 1  # invalidate any pending pre-compaction
        self._transcript_events = list(session.get("transcript_events") or [])
        self._import_backend_state(session.get("backend_state") or {})
        self._restore_transcript(self._transcript_events)
        self._update_session_name_label()
        self._set_idle_status()
        if self._toolkit is not None:
            self._toolkit.reset_agent_state()
        self.input.setFocus(Qt.FocusReason.OtherFocusReason)
        return True

    def _clear_transcript_widgets(self):
        self.transcript_widget.setUpdatesEnabled(False)
        try:
            self.transcript_widget.hide()
            try:
                while self.transcript_layout.count() > 1:
                    item = self.transcript_layout.takeAt(0)
                    w = item.widget()
                    if w is not None:
                        w.deleteLater()
            finally:
                self.transcript_widget.show()
        finally:
            self.transcript_widget.setUpdatesEnabled(True)
        self._update_empty_state()

    def _clear_live_ui(self):
        worker_was_active = self._worker is not None
        # Stop any active worker BEFORE clearing widgets to prevent crashes
        if worker_was_active:
            self._stop_active_worker()
        if self._toolkit is not None:
            self._toolkit.cancel_pending_ask_user()
        self._dismiss_ask_user_card()
        self._clear_transcript_widgets()
        self._set_idle_status()
        self._typing_widget = None
        self._current_agent_turn = None
        self._current_tool_row = None
        self._current_feedback = None
        self._current_text = ""
        self._tool_progress_text = ""
        self._showing_tool_progress = False
        self._pending_stream_render = False
        self._pending_stream_kind = None
        self._pending_stream_scroll = False
        self._stream_render_timer.stop()
        self._last_stream_render_at = 0.0
        self._thinking_display = ""
        self._thinking_text = ""
        self._thinking_started = False
        self._current_text_truncated = False
        self._status_timer.stop()
        self._scroll_locked = False
        if not worker_was_active:
            self._stop_requested = False

    def _on_send(self):
        if self._worker is not None:
            return
        message = self.input.toPlainText().strip()
        if not message:
            return

        trace_id = new_trace_id()
        trace_started_at = time.monotonic()
        backend = self._get_backend()
        if backend is None:
            self._report_setup_problem(
                "No backend configured. Open Settings.",
                QCoreApplication.translate("ChatDock", "No backend configured. Open Settings."),
            )
            return
        err = backend.validate()
        if err:
            self._report_setup_problem(err, display_backend_feedback(err))
            return
        self._setup_problem = ""

        self._ttft_trace_id = trace_id
        self._ttft_started_at = trace_started_at
        self._turn_started_at = trace_started_at
        self._ttft_first_ui_render_logged = False
        log_ttft_event(
            "send_accepted",
            trace_id=trace_id,
            started_at=trace_started_at,
        )
        self._remember_prompt(message)
        if self._toolkit is not None:
            self._toolkit.pyqgis_streak = 0  # new request: fresh run_pyqgis budget
        self.input.clear()
        self._resize_input()
        self._add_user_message(message)
        # Reset scroll lock and force-scroll to bottom. The user just hit
        # send, so they want to see the response that follows. We use
        # the deferred-scroll path so the new message widget has been
        # laid out into the scroll range first.
        self._scroll_locked = False
        self._scroll_to_bottom_after_layout()
        self._stop_requested = False
        self._streaming = False
        self._pending_tool = None
        self._current_feedback = None
        self._current_text = ""
        self._tool_progress_text = ""
        self._showing_tool_progress = False
        self._pending_stream_render = False
        self._pending_stream_kind = None
        self._pending_stream_scroll = False
        self._stream_render_timer.stop()
        self._last_stream_render_at = 0.0
        self._thinking_display = ""
        self._thinking_text = ""
        self._current_agent_turn = None
        self._current_tool_row = None
        self._thinking_started = False
        self._current_text_truncated = False

        self.send_btn.setEnabled(False)
        self.send_btn.setVisible(False)
        self.stop_btn.setEnabled(True)
        self.stop_btn.setVisible(True)
        self._set_status(QCoreApplication.translate("ChatDock", "Thinking"), _TEXT_3, spinning=True)
        self._set_tool_progress(QCoreApplication.translate("ChatDock", "Thinking…"))

        # Bump the generation counter so any in-flight background pre-compaction
        # detects that a new send has started and discards its stale result.
        self._history_generation += 1

        self._worker = ChatWorker(
            backend,
            message,
            self._history,
            trace_id=trace_id,
            trace_started_at=trace_started_at,
        )
        self._worker._launched_for_session = self._active_session_id
        self._worker.event.connect(
            lambda ev, w=self._worker: self._on_event(ev, w)
        )
        self._worker.finished_history.connect(
            lambda history, worker=self._worker: self._on_finished(history, worker)
        )
        self._worker.finished.connect(
            lambda *_, worker=self._worker: self._on_worker_thread_finished(worker)
        )
        self._worker.start()

    def _on_stop(self):
        if self._worker is not None:
            if self._stop_requested:
                # Already stopping — ignore repeat calls (ESC auto-repeat,
                # multiple Stop clicks).  Without this guard, the second
                # call hits _finish_streaming() with _current_text already
                # cleared, which creates a NEW empty agent turn and marks
                # it "— Stopped —", spamming the transcript.
                return
            self._stop_requested = True
            self._worker.stop()
            # Finalize the partial turn in place instead of deleting it, so
            # the user keeps any text that was already streamed.
            self._finish_streaming()
            if self._current_agent_turn is not None:
                self._mark_current_turn_stopped()
            self._current_tool_row = None
            self._pending_tool = None
            self._current_feedback = None
            self._current_text = ""
            self._tool_progress_text = ""
            self._showing_tool_progress = False
            self._pending_stream_render = False
            self._pending_stream_kind = None
            self._pending_stream_scroll = False
            self._stream_render_timer.stop()
            # Cooperatively cancel any main-thread operation (run_pyqgis,
            # processing.run, create_chart, get_layer_statistics). The worker
            # also stops the agent loop, but main-thread work needs a separate
            # signal because it can be stuck inside exec/processing.run.
            if self._request_cancel is not None:
                try:
                    self._request_cancel()
                except Exception:  # nosec B110
                    pass
            if self._toolkit is not None:
                self._toolkit.cancel_pending_ask_user()
            self._dismiss_ask_user_card()  # a stopped turn must not leave an answerable card up
            self.stop_btn.setEnabled(False)
            self._set_status(QCoreApplication.translate("ChatDock", "Stopping"), _WARN, spinning=True)

    # ------------------------------------------------------------------ #
    def _on_event(self, ev, worker=None):
        if self._stop_requested:
            return
        # Drop events from a stale worker (session switch, new send, or
        # _stop_active_worker detach).  Without this, late DONE events from an
        # old worker create spurious empty turns in the new session's UI.
        if worker is not None and worker is not self._worker:
            return
        if ev.type == EventType.TEXT:
            self._hide_typing()
            delta = ev.data.get("text", "")
            if delta:
                turn = self._get_or_create_agent_turn()
                if self._current_tool_row is not None:
                    self._current_tool_row.append_reasoning(delta)
                    if self._tool_progress_text and not self._tool_progress_text.endswith(("\n", " ")):
                        self._tool_progress_text += "\n"
                    self._tool_progress_text += delta
                    self._showing_tool_progress = True
                    self._schedule_stream_render("tool")
                    return

                if not delta.strip() and self._showing_tool_progress:
                    # A whitespace-only delta must not replace the live
                    # progress line with a bare cursor mid-wait; buffer it
                    # so real text still arrives intact later.
                    self._current_text += delta
                    return

                # Final-answer text begins after thinking/progress. Collapse
                # the thinking block so the turn stays compact.
                if self._showing_tool_progress:
                    turn.clear_streaming_text()
                    self._tool_progress_text = ""
                    self._showing_tool_progress = False
                    self._last_stream_render_at = 0.0
                if self._thinking_started and self._current_agent_turn is not None:
                    try:
                        self._current_agent_turn.finalize_thinking()
                    except Exception:  # nosec B110
                        pass
                    self._thinking_started = False

                if not self._streaming:
                    self._streaming = True
                    self._set_status(QCoreApplication.translate("ChatDock", "Answering"), _TEXT_3, spinning=True)
                if not self._current_text and isinstance(delta, BackendFeedback):
                    self._current_feedback = delta
                else:
                    self._current_feedback = None
                self._current_text += delta
                if len(self._current_text) > _MAX_TURN_TEXT_CHARS:
                    if not self._current_text_truncated:
                        self._current_text = self._current_text[:_MAX_TURN_TEXT_CHARS] + "\n\n… (truncated)"
                        self._current_text_truncated = True
                        self._schedule_stream_render("final")
                    return
                self._schedule_stream_render("final")

        elif ev.type == EventType.TOOL_USE:
            self._flush_stream_render()
            self._hide_typing()
            turn = self._get_or_create_agent_turn()
            turn_event = self._ensure_current_turn_event()
            if self._current_text:
                # In a tool turn, any prose emitted before the tool call is
                # progress/reasoning. Keep it visible in the thinking block
                # and remove it from the final-answer buffer.
                if self._current_text.strip():
                    self._append_thinking_text(self._current_text)
                turn.clear_streaming_text()
                self._current_feedback = None
                self._current_text = ""
                self._streaming = False
            self._finish_streaming()
            tool_name = ev.data.get("name", "tool")
            tool_input = ev.data.get("input", {})
            if self._showing_tool_progress:
                turn.clear_streaming_text()
                self._tool_progress_text = ""
                self._showing_tool_progress = False
            self._pending_tool = (tool_name, tool_input)
            self._current_tool_row = turn.add_tool(tool_name, tool_input)
            if turn_event is not None:
                turn_event.setdefault("tools", []).append({
                    "name": tool_name,
                    "input": tool_input,
                })
            detail = humanize_tool_name(tool_name)  # same label as the tool row
            if tool_name == "run_processing":
                alg_id = (tool_input or {}).get("alg_id")
                if alg_id:
                    detail = str(alg_id)
            elif tool_name == "run_pyqgis":
                code = (tool_input or {}).get("code", "")
                detail = QCoreApplication.translate("ChatDock", "Python code")
                if code:
                    first_line = code.strip().split("\n")[0]
                    if first_line:
                        detail = first_line[:60]
            self._set_tool_progress(
                QCoreApplication.translate("ChatDock", "Processing `{detail}`…\n").format(detail=detail))
            self._set_status(
                QCoreApplication.translate("ChatDock", "Running {detail}").format(detail=detail), _TEXT_3, spinning=True
            )
            self._maybe_scroll_to_bottom()
            # Main-thread tools (e.g. run_pyqgis) block the UI for their
            # whole duration, and the blocking call is already queued on
            # the event loop right behind this slot — without a synchronous
            # repaint the status above would never reach the screen.
            try:
                self.repaint()
            except RuntimeError:
                pass

        elif ev.type == EventType.TOOL_RESULT:
            self._flush_stream_render()
            result = ev.data.get("result", "")
            tool_name = ev.data.get("name", "tool")
            # prefer the structured is_error / cancelled flags that
            # the backends compute. Fall back to the old string-prefix
            # heuristic for forward-compat with any third-party backend.
            is_err = ev.data.get("is_error")
            if is_err is None:
                is_err = str(result).startswith("Error") or str(result).startswith("error")
            is_cancelled = bool(ev.data.get("cancelled"))
            if self._current_tool_row is not None:
                self._current_tool_row.set_result(str(result), is_err, is_cancelled=is_cancelled)
                self._current_tool_row = None
            turn_event = self._ensure_current_turn_event()
            if turn_event is not None:
                tools = turn_event.setdefault("tools", [])
                if tools:
                    tools[-1].update({
                        "name": tool_name,
                        "result": str(result),
                        "is_error": bool(is_err),
                        "cancelled": is_cancelled,
                    })
            self._pending_tool = None
            # Surface cancellation as a clear status update so the user
            # knows the tool didn't return a real error.
            if is_cancelled:
                if self._current_agent_turn is not None:
                    self._current_agent_turn.clear_streaming_text()
                self._tool_progress_text = ""
                self._showing_tool_progress = False
                self._set_status(QCoreApplication.translate("ChatDock", "Stopped"), _WARN, icon="—", cancelled=True)
            else:
                elapsed = ""
                if tool_name == "run_pyqgis" and not is_err:
                    try:
                        parsed = json.loads(str(result))
                        slow_ms = parsed.get("slow_ms")
                        if slow_ms is not None:
                            elapsed = QCoreApplication.translate("ChatDock", " (took {seconds}s)").format(
                                seconds=QLocale().toString(slow_ms / 1000.0, "f", 1)
                            )
                    except (ValueError, TypeError):
                        pass
                if is_err:
                    self._set_tool_progress(QCoreApplication.translate(
                        "ChatDock", "`{tool}` failed — waiting for the model to adjust"
                    ).format(tool=humanize_tool_name(tool_name)))
                else:
                    self._set_tool_progress(QCoreApplication.translate(
                        "ChatDock", "Finished `{tool}`{elapsed} — waiting for the model's next step"
                    ).format(tool=humanize_tool_name(tool_name), elapsed=elapsed))
                self._set_status(QCoreApplication.translate("ChatDock", "Thinking"), _TEXT_3, spinning=True)
            self._maybe_scroll_to_bottom()

        elif ev.type == EventType.ASK_USER:
            self._flush_stream_render()
            self._show_ask_user(
                ev.data.get("question", ""),
                ev.data.get("options", []),
                ev.data.get("allow_free_text", True),
            )

        elif ev.type == EventType.VISUALIZATION:
            self._flush_stream_render()
            viz = ev.data.get("type")
            d = ev.data.get("data", {})
            if viz == "chart":
                self._add_chart(d)
            elif viz == "stats":
                self._add_stats(d)
            elif viz == "gif":
                self._add_gif(d)
            elif viz == "file":
                self._add_file(d)

        elif ev.type == EventType.CONNECTING:
            # HTTP transport is establishing a fresh TCP+TLS connection.
            # Shown briefly before THINKING so the user knows the delay is
            # network-level, not the model being slow.
            self._set_status(QCoreApplication.translate("ChatDock", "Connecting"), _TEXT_3, spinning=True)

        elif ev.type == EventType.THINKING:
            self._flush_stream_render()
            self._hide_typing()
            thinking_text = ev.data.get("text", "")
            if thinking_text:
                try:
                    self._append_thinking_text(thinking_text)
                except Exception:  # nosec B110
                    pass
            self._set_status(QCoreApplication.translate("ChatDock", "Thinking"), _TEXT_3, spinning=True)

        elif ev.type == EventType.COMPACTION:
            self._flush_stream_render()
            self._add_compaction_notice()

        elif ev.type == EventType.ERROR:
            self._flush_stream_render()
            self._hide_typing()
            self._finish_streaming()
            turn = self._current_agent_turn
            if turn is not None and not turn.has_content():
                # Nothing but the "Thinking…" line was ever shown: drop the empty widget, it only
                # leaves a blank gap above the error bubble.
                self._remove_current_agent_turn()
            else:
                # Close the turn here, or its tool calls are saved into the next turn.
                self._finalize_current_turn_event()
                self._current_agent_turn = None
            self._current_tool_row = None
            self._pending_tool = None
            error = ev.data.get("error", "")
            short_error = str(error)
            display_error = str(display_backend_feedback(error))
            tb = str(ev.data.get("traceback", ""))
            if tb and tb.strip():
                # Show the readable summary first, then the full traceback
                # after a separator so debugging detail is still available.
                full_text = f"{short_error}\n\n— Traceback —\n{tb}"
                display_error = QCoreApplication.translate(
                    "ChatDock", "{error}\n\n— Traceback —\n{traceback}"
                ).format(error=display_error, traceback=tb)
            else:
                full_text = short_error
            self._add_error_message(full_text, display=display_error)
            self._save_current_session()

        elif ev.type == EventType.DONE:
            self._flush_stream_render()
            self._hide_typing()
            if self._current_agent_turn is not None or self._current_text:
                # Not after an ERROR that already closed the turn: _finish_streaming would
                # add an empty turn widget under the error bubble.
                self._finish_streaming()
                self._add_turn_footer()
            self._finalize_current_turn_event()
            self._save_current_session()
            self._streaming = False
            self._thinking_started = False
            self._thinking_display = ""
            self._thinking_text = ""
            self._tool_progress_text = ""
            self._showing_tool_progress = False
            self._current_agent_turn = None
            if not self._status_cancelled:
                self._set_idle_status()
            # The final render still grows (tables, footer); never pull back a user who scrolled up.
            self._scroll_to_bottom_after_layout()
            self._pending_tool = None

    def _display_answer(self):
        if self._current_feedback is not None:
            return display_backend_feedback(self._current_feedback)
        if self._current_text_truncated:
            return self._current_text[:_MAX_TURN_TEXT_CHARS] + QCoreApplication.translate(
                "ChatDock", "\n\n… (truncated)"
            )
        return self._current_text

    def _finish_streaming(self):
        """Finalize streaming text in current agent turn — applies full markdown.

        The bubble already received every final-answer token via
        set_streaming_text, so we just call finalize_text to apply full
        markdown (code blocks, tables, headings) and drop the cursor.
        Tool/progress prose lives in thinking/tool-row buffers instead.
        """
        self._flush_stream_render()
        if self._current_text:
            turn = self._get_or_create_agent_turn()
            turn.finalize_text(self._display_answer())
            turn.finalize()
            turn_event = self._ensure_current_turn_event()
            if turn_event is not None:
                turn_event["text"] = self._current_text
        elif self._current_agent_turn is not None:
            self._current_agent_turn.clear_streaming_text()
            self._current_agent_turn.finalize()
        elif self._current_agent_turn is None:
            # No text and no turn yet — create an empty turn so the tool row
            # has somewhere to live.
            self._get_or_create_agent_turn()

    def _add_turn_footer(self):
        """Stamp the finished turn with its model and how long it took."""
        turn = self._current_agent_turn
        if turn is None:
            return
        conn, model = self._connection_labels()
        started = self._turn_started_at
        elapsed = format_elapsed(time.monotonic() - started) if started else ""
        turn.set_footer(model or conn, elapsed)
        turn_event = self._ensure_current_turn_event()
        if turn_event is not None:
            raw_conn, _ = self._connection_labels(display=False)
            turn_event["model"] = model or raw_conn
            turn_event["elapsed"] = elapsed

    def _remove_current_agent_turn(self):
        turn = self._current_agent_turn
        if turn is None:
            return
        container = turn.parentWidget()
        if container is not None:
            self.transcript_layout.removeWidget(container)
            container.deleteLater()
            self._update_empty_state()
        self._current_agent_turn = None
        self._current_turn_event = None

    def _set_tool_progress(self, text: str):
        """Show temporary tool progress in the response area.

        This is UI-owned progress, not final answer content. It is cleared as
        soon as the backend starts streaming the actual answer.
        """
        if not text:
            return
        self._flush_stream_render()
        turn = self._get_or_create_agent_turn()
        self._tool_progress_text = text
        self._showing_tool_progress = True
        turn.set_progress_text(self._tool_progress_text)

    def _stream_render_interval(self) -> float:
        """Render budget for streamed text — longer answers re-render less often.

        QTextCursor incremental layout is O(δ), so the main thread cost stays
        small even for long answers. We can keep a much tighter interval than
        the old QLabel-based path. 16 ms is ~60fps; we scale gently so the QGIS
        canvas stays smooth on massive outputs.
        """
        n = len(self._current_text)
        if n <= 2_000:
            return _STREAM_RENDER_INTERVAL_S
        if n <= 8_000:
            return 0.024
        if n <= 24_000:
            return 0.033
        return 0.050

    def _schedule_stream_render(self, kind: str):
        """Throttle expensive rich-text rendering during stream floods."""
        self._pending_stream_render = True
        self._pending_stream_kind = kind
        self._pending_stream_scroll = self._pending_stream_scroll or not self._scroll_locked

        now = time.monotonic()
        interval = self._stream_render_interval()
        elapsed = now - self._last_stream_render_at
        if self._last_stream_render_at <= 0.0 or elapsed >= interval:
            self._flush_stream_render(now)
            return

        delay_ms = max(1, int((interval - elapsed) * 1000))
        if not self._stream_render_timer.isActive():
            self._stream_render_timer.start(delay_ms)

    def _flush_stream_render(self, now=None):
        """Render the latest accumulated stream state once."""
        if not self._pending_stream_render:
            return
        self._stream_render_timer.stop()
        kind = self._pending_stream_kind
        should_scroll = self._pending_stream_scroll and not self._scroll_locked
        self._pending_stream_render = False
        self._pending_stream_kind = None
        self._pending_stream_scroll = False

        turn = self._get_or_create_agent_turn()
        if kind == "tool":
            # Progress while a tool runs — a plain status line, not the answer bubble.
            turn.set_progress_text(self._tool_progress_text)
        elif kind == "final":
            turn.set_streaming_text(self._display_answer())

        is_emit_kind = kind in ("tool", "final")
        if is_emit_kind and not self._ttft_first_ui_render_logged:
            self._ttft_first_ui_render_logged = True
            log_ttft_event(
                "first_ui_render",
                trace_id=self._ttft_trace_id,
                started_at=self._ttft_started_at,
            )
        self._last_stream_render_at = now if now is not None else time.monotonic()
        if should_scroll:
            self._maybe_scroll_to_bottom()

    def _append_thinking_text(self, text: str):
        """Append progress/reasoning text into the turn's thinking block."""
        if not text:
            return
        turn = self._get_or_create_agent_turn()
        if not self._thinking_started:
            try:
                turn.add_thinking_block()
            except Exception:  # nosec B110
                pass
            self._thinking_started = True

        self._thinking_text = self._join_thinking_text(self._thinking_text, str(text))
        self._thinking_display = self._join_thinking_text(self._thinking_display, display_backend_feedback(text))
        turn.set_thinking_text(self._thinking_display)
        turn_event = self._ensure_current_turn_event()
        if turn_event is not None:
            turn_event["thinking"] = self._thinking_text

    @staticmethod
    def _join_thinking_text(previous, text):
        if previous and not previous.endswith((" ", "\n")):
            if not text.startswith((" ", "\n", ".", ",", ":", ";", ")")):
                previous += " "
        return (previous + text)[:_MAX_THINKING_TEXT_CHARS]

    def _reset_run_ui(self):
        """Restore the Send/Stop buttons and status to the idle state.

        Centralizes the button restoration that used to live only in
        ``_on_finished`` so it can be reused by the stop/session-switch paths
        when a worker is blocked and never emits its ``finished_history``
        signal.  Qt raises ``RuntimeError`` on access to a deleted C++ widget;
        such errors are swallowed so cleanup of a hung worker always restores
        the UI rather than leaving the Stop button disabled forever.
        """
        try:
            self._update_send_enabled()
            self.send_btn.setVisible(True)
            self.stop_btn.setEnabled(False)
            self.stop_btn.setVisible(False)
            self._set_idle_status()
        except RuntimeError:
            pass
        self._stop_requested = False

    def _on_finished(self, history, worker=None):
        if worker is not None and worker is not self._worker:
            return
        # Discard result if the session was switched while this worker was running.
        # Without this guard the queued finished_history signal fires AFTER
        # _switch_to_session resets _active_session_id, saving old state into the
        # new session (which then restores an old --resume session_id on next send).
        if worker is not None and getattr(worker, "_launched_for_session", None) != self._active_session_id:
            return
        self._history = history if history is not None else self._history
        self._save_current_session()
        # NOTE: do NOT call _finish_streaming here — the DONE event handler
        # already finalized the turn and reset _current_agent_turn to None.
        # Calling it again would re-create an empty turn and call
        # finalize_text(self._current_text) on it, producing a second bubble
        # with the same text (the "double response" bug).
        self._hide_typing()
        self._stream_render_timer.stop()
        self._pending_stream_render = False
        self._reset_run_ui()
        # _scroll_locked is left as it is: the last render may still be growing, and a user who
        # scrolled up must not be pulled back. The next send clears it.
        self._thinking_started = False
        # Clear the worker reference here (not only in
        # _on_worker_thread_finished) so the UI recovers even if the
        # QThread.finished signal is delayed or lost in PyQt6.
        if worker is not None and worker is self._worker:
            self._worker = None
        if self._ui_rebuild_pending:
            # shortcut: only a turn that ends here applies a deferred text-size change; one that
            # is abandoned (hung worker, session switch) waits for the next finished turn.
            QTimer.singleShot(0, self.rebuild_ui)

    def _maybe_precompact(self):
        """Start a background pre-compaction pass after a turn fully finishes.

        Runs only when history is above the compaction threshold and no worker
        is active.  The daemon thread snapshots the current history, calls
        ``backend.precompact_history()``, then posts the result back to the
        main thread via ``QTimer.singleShot(0, ...)``.  The result is applied
        only when the generation counter is unchanged (i.e. no new send or
        session switch happened) and the dock is still idle — otherwise it is
        silently discarded.  The inline compaction path inside ``send()``
        remains the fallback and is never touched.
        """
        if self._worker is not None:
            return
        backend = None
        try:
            backend = self._get_backend()
        except Exception:  # nosec B110
            pass
        if backend is None:
            return
        # Use the chat model string to decide whether compaction is needed.
        try:
            model = backend.config.get("model") or ""
        except Exception:  # nosec B110
            return
        if not should_compact(self._history, model):
            return

        # Take a snapshot so the thread works on an immutable copy.
        snapshot = list(self._history)
        generation_at_start = self._history_generation

        def _should_stop():
            # Abort if a new send started (generation bumped) or dock is closing.
            return self._history_generation != generation_at_start

        def _run():
            try:
                result = backend.precompact_history(snapshot, _should_stop)
            except Exception:  # nosec B110
                return

            def _apply():
                # Re-check on the main thread before mutating any state.
                try:
                    if (
                        self._history_generation != generation_at_start
                        or self._worker is not None
                    ):
                        return
                    self._history = result
                    self._save_current_session()
                except Exception:  # nosec B110
                    pass

            try:
                QTimer.singleShot(0, _apply)
            except Exception:  # nosec B110
                pass

        try:
            threading.Thread(
                target=_run, name="agenticgis-precompact", daemon=True
            ).start()
        except Exception:  # nosec B110
            pass

    def _on_worker_thread_finished(self, worker):
        for signal_name in ("event", "finished_history", "finished"):
            try:
                getattr(worker, signal_name).disconnect()
            except Exception:  # nosec B110
                pass
        if worker is self._worker:
            self._worker = None
        # Safety-net UI recovery.  _on_finished (via finished_history) usually
        # handles this, but if send() raised BaseException — or the
        # finished_history signal was lost in PyQt6 — _on_finished never runs.
        # The QThread.finished signal always fires, so this is the guaranteed
        # recovery path.  Calling _reset_run_ui() twice is harmless — but not when a
        # newer turn is already running (old worker detached by a session switch, new
        # prompt sent before its thread ended): that would hide Stop on a live turn.
        if self._worker is None:
            self._reset_run_ui()
        # Fire background pre-compaction now that the turn is fully done and
        # the worker reference has been cleared.  This runs after
        # _on_finished() has already persisted the new history, so the session
        # is consistent before we attempt to compact it.
        self._maybe_precompact()
