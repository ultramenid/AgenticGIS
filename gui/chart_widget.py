"""Chart widget — dark palette, Qt QPainter only.

Uses only Qt QPainter — no matplotlib, no external dependencies.
Renders charts embedded directly in the chat transcript.

Types: bar, hbar, line, pie, scatter, sankey.

Interactive: hover a bar / line point / pie slice / sankey flow to highlight it and
read the value in a tooltip that follows the cursor. Click to pin the
tooltip in place; click again or move off the chart to unpin. With keyboard
focus the arrow keys step through the values and Escape unpins.
Right-click for a menu to copy the data as TSV or save the chart.
"""

import math

from qgis.PyQt.QtCore import QCoreApplication, Qt, QPoint, QPointF, QSize, QRect, QRectF
from qgis.PyQt.QtGui import (
    QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QBrush, QPolygon, QGuiApplication,
)
from qgis.PyQt.QtWidgets import QFrame, QMenu, QSizePolicy

from .backend_feedback import display_backend_feedback
from .downloadable import HoverDownloadButton, button_size, save_widget_png, _safe_name
from .formatting import format_number, localize_decimal
from .theme import (
    fs,
    menu_qss,
    ui_font,
    DOCK_SURFACE as _SURFACE,
    DOCK_BORDER as _BORDER,
    DOCK_TEXT as _TEXT,
    DOCK_TEXT_2 as _TEXT_2,
    DOCK_TEXT_3 as _TEXT_3,
    DOCK_BLUE,
    DOCK_DANGER,
    DOCK_SUCCESS,
    DOCK_WARN,
)

# Design tokens — darker, softer (match chat_dock.py)

# Default A-to-B palette for charts. Custom chart_data["colors"] still wins.
GRADIENT_START = "#79a883"
GRADIENT_END = "#d9a35f"

# Rows drawn per chart type; a pie folds everything past its sixth slice into "Other".
_LIMITS = {"bar": 10, "hbar": 20, "line": 20, "scatter": 500, "sankey": 60}
_PIE_SLICES = 7


def _font(size, weight=QFont.Weight.Normal):
    return ui_font(size + 2, weight)


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _mix(a, b, ratio):
    a, b = QColor(a), QColor(b)
    return QColor(
        round(a.red() + (b.red() - a.red()) * ratio),
        round(a.green() + (b.green() - a.green()) * ratio),
        round(a.blue() + (b.blue() - a.blue()) * ratio),
    )


def _categorical_color(index):
    """Eight theme-derived hues for charts where colour names a category (pie, sankey).

    Neighbours alternate hue and lightness, so they stay apart for colour-blind readers too.
    """
    i = index % 8
    if i < 4:
        return QColor((DOCK_BLUE, DOCK_WARN, DOCK_DANGER, DOCK_SUCCESS)[i])
    source = (DOCK_WARN, DOCK_BLUE, DOCK_SUCCESS, DOCK_DANGER)[i - 4]
    return _mix(source, _SURFACE, 0.45) if i % 2 == 0 else _mix(source, _TEXT, 0.55)


class ChartWidget(QFrame):
    """Renders bar, hbar, line, pie/donut, scatter, or sankey charts from chart data.

    Interactive: hover an element to highlight + show a tooltip with its
    value; click to pin the tooltip; right-click to copy the data.
    """

    def __init__(self, chart_data, parent=None):
        super().__init__(parent)
        self.chart_data = chart_data
        self.chart_type = chart_data.get("chart_type", "bar")
        if self.chart_type not in ("bar", "hbar", "line", "pie", "scatter", "sankey"):
            self.chart_type = "bar"
        self.title = chart_data.get("title", "")
        self.data = chart_data.get("data", [])
        if not isinstance(self.data, list):
            self.data = []
        # Custom color palette. None or empty falls back to the gradient.
        # The list cycles if shorter than the data — caller can supply
        # 1-N entries and we'll repeat.
        raw_colors = chart_data.get("colors") or []
        self._custom_colors = [str(c) for c in raw_colors if isinstance(c, str) and c]
        self._valid = self._valid_rows()
        self._mode_cache = None
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        # Hit-test regions populated by _draw_*.
        self._hit_regions = []
        self._hover_index = -1
        self._pinned_index = -1
        self._cursor_pos = QPoint(0, 0)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        # Tab reaches the chart (a click does not, so the composer keeps its focus).
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAccessibleName(str(display_backend_feedback(self.title) or ""))
        self.setAccessibleDescription("; ".join(
            ", ".join(format_number(v) for v in row.values()) for row in self._valid[:20]
        ))
        # Save the chart as a PNG image.
        HoverDownloadButton(
            self, self._save, tooltip=QCoreApplication.translate("ChartWidget", "Save chart (PNG)"), persistent=True
        )

    def _save(self):
        # Export a fresh copy at a fixed width: the live chart is as narrow as the dock and may
        # carry a pinned tooltip.
        clone = ChartWidget(self.chart_data)
        clone.resize(800, 100)
        clone.resize(800, clone.sizeHint().height())
        try:
            return save_widget_png(self, clone, _safe_name(self.title, "chart", ".png"))
        finally:
            clone.deleteLater()

    # ── Data and layout ──────────────────────────────────────────────────

    def _valid_rows(self):
        """Rows this chart type can draw; non-finite numbers would poison every scale."""
        rows = [d for d in self.data if isinstance(d, dict)]
        if self.chart_type == "scatter":
            return [d for d in rows if _finite(d.get("x")) and _finite(d.get("y"))]
        rows = [d for d in rows if _finite(d.get("value"))]
        if self.chart_type == "sankey":
            return [d for d in rows if d["value"] > 0 and "source" in d and "target" in d]
        if self.chart_type == "pie":
            return [d for d in rows if d["value"] > 0]
        return rows

    def _mode(self):
        """Chart type actually drawn: vertical bars become rows when their labels would not fit."""
        if self.chart_type != "bar" or not self._valid:
            return self.chart_type
        if self._mode_cache is None or self._mode_cache[0] != self.width():
            bars = self._valid[:_LIMITS["bar"]]
            fm = QFontMetrics(_font(8))
            need = min(
                max(fm.horizontalAdvance(str(b.get("label", ""))) for b in bars),
                fm.horizontalAdvance("n" * 10),
            )
            gutter = max(fm.horizontalAdvance(format_number(b["value"])) for b in bars) + 6
            # Same arithmetic as _draw_bar: a label gets its whole slot, and one pixel covers rounding.
            fits = int((self.width() - 32 - gutter) / len(bars)) >= need + 1
            self._mode_cache = (self.width(), "bar" if fits else "hbar")
        return self._mode_cache[1]

    def _legend_below(self):
        # Beside the pie a legend gets under half the card, which cuts class names short in a narrow dock.
        return self.width() < fs(400)

    def _note(self):
        """Footnote that says when the chart is not the whole data."""
        shown = len(self._valid)
        if self._mode() != "pie":
            shown = min(shown, _LIMITS[self._mode()])
        if not shown:
            return ""
        total = self.chart_data.get("total_rows")
        total = max(len(self.data), total if isinstance(total, int) else 0)
        truncated = self.chart_data.get("truncated")
        scanned = self.chart_data.get("scanned_features")
        parts = []
        if shown < total:
            parts.append(QCoreApplication.translate("ChartWidget", "Showing {shown} of {total}").format(
                shown=format_number(shown), total=format_number(total)
            ))
        elif truncated and not scanned:
            parts.append(QCoreApplication.translate("ChartWidget", "Showing the first {shown}").format(
                shown=format_number(shown)
            ))
        if truncated and scanned:
            parts.append(QCoreApplication.translate("ChartWidget", "Based on the first {scanned} features").format(
                scanned=format_number(scanned)
            ))
        return " · ".join(parts)

    def minimumSizeHint(self):
        return QSize(100, 180)

    def sizeHint(self):
        mode = self._mode()
        if mode == "hbar":
            return QSize(400, fs(64) + fs(24) * max(1, min(len(self._valid), _LIMITS["hbar"])))
        if mode == "sankey":
            return QSize(400, 320)
        if mode == "pie" and self._legend_below():
            return QSize(400, 260 + fs(18) * min(len(self._valid), _PIE_SLICES))
        return QSize(400, 260)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self.updateGeometry()  # the height depends on the width (bar → rows, pie legend below)

    # ── Painting ─────────────────────────────────────────────────────────

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        try:
            self._paint(painter)
        except Exception:
            try:
                self._paint_failed(painter)
            except Exception:  # nosec B110
                pass
        finally:
            painter.end()

    def _paint_failed(self, painter):
        self._hit_regions = []
        painter.setClipping(False)
        painter.setFont(_font(9))
        painter.setPen(QColor(_TEXT_3))
        painter.drawText(
            self.rect(), Qt.AlignmentFlag.AlignCenter, QCoreApplication.translate("ChartWidget", "Could not draw chart")
        )

    def _paint(self, painter):
        painter.setPen(QPen(QColor(DOCK_BLUE if self.hasFocus() else _BORDER), 1))
        painter.setBrush(QBrush(QColor(_SURFACE)))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 12, 12)

        pad = 16
        rect = self.rect().adjusted(pad, pad, -pad, -pad)

        title_h = 0
        if self.title:
            font = _font(10, QFont.Weight.Bold)
            painter.setFont(font)
            painter.setPen(QColor(_TEXT))
            # Stop short of the save button, which overlaps the padding by all but 10 px of its width.
            title = QFontMetrics(font).elidedText(
                str(display_backend_feedback(self.title)), Qt.TextElideMode.ElideRight,
                rect.width() - button_size() + 6,
            )
            painter.drawText(
                rect.left(), rect.top(), rect.width(), fs(20),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title
            )
            title_h = fs(24)

        note = self._note()
        note_h = 0
        if note:
            font = _font(8)
            painter.setFont(font)
            painter.setPen(QColor(_TEXT_3))
            fm = QFontMetrics(font)
            # Two parts may not fit one line in a narrow dock; stack them rather than cut the second one off.
            lines = [note] if fm.horizontalAdvance(note) <= rect.width() else note.split(" · ")
            note_h = fm.height() * len(lines) + 6
            for i, line in enumerate(lines):
                painter.drawText(
                    rect.left(), rect.bottom() - note_h + 6 + i * fm.height(), rect.width(), fm.height(),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    fm.elidedText(line, Qt.TextElideMode.ElideRight, rect.width()),
                )

        chart_rect = rect.adjusted(0, title_h, 0, -note_h)

        # Clear and rebuild hit regions each paint
        self._hit_regions = []

        mode = self._mode()
        rows = self._valid if mode == "pie" else self._valid[:_LIMITS[mode]]
        painter.save()
        painter.setClipRect(chart_rect.adjusted(-4, -4, 4, 4))
        if not rows:
            self._draw_empty(painter, chart_rect)
        elif mode == "bar":
            self._draw_bar(painter, chart_rect, rows)
        elif mode == "line":
            self._draw_line(painter, chart_rect, rows)
        elif mode == "pie":
            self._draw_pie(painter, chart_rect, rows)
        elif mode == "hbar":
            self._draw_hbar(painter, chart_rect, rows)
        elif mode == "scatter":
            self._draw_scatter(painter, chart_rect, rows)
        elif mode == "sankey":
            self._draw_sankey(painter, chart_rect, rows)
        painter.restore()

        # Highlight the hovered or pinned element with a thin outline
        active = self._active_index()
        if 0 <= active < len(self._hit_regions):
            region = self._hit_regions[active]
            kind = region["kind"]
            painter.save()
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if kind == "bar":
                _rect = region["rect"]
                painter.setPen(QPen(QColor(_TEXT), 1.5))
                painter.drawRect(_rect.adjusted(-1, -1, 1, 1))
            elif kind == "line":
                _rect = region["rect"]
                painter.setBrush(QBrush(QColor(_TEXT)))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(_rect)
            painter.restore()
            self._draw_inspector(painter, chart_rect, region)

    def _add_hit_region(self, **region):
        self._hit_regions.append(region)

    def _color_at(self, index, total=None, categorical=False):
        """Return the QColor for the i-th data point.

        If a custom palette was supplied via chart_data["colors"],
        cycle through it. Otherwise use the categorical hues when colour
        names the category, else interpolate across the default A-to-B gradient.
        """
        if self._custom_colors:
            return QColor(self._custom_colors[index % len(self._custom_colors)])
        if categorical:
            return _categorical_color(index)
        total = max(1, int(total or len(self.data) or 1))
        if total == 1:
            ratio = 0.0
        else:
            ratio = max(0.0, min(1.0, index / float(total - 1)))
        return _mix(GRADIENT_START, GRADIENT_END, ratio)

    def _format_value(self, value):
        return format_number(value)

    def _draw_inspector(self, painter, chart_rect, region):
        label = str(region.get("label", ""))
        value = self._format_value(region.get("value", ""))
        raw_label = str(region.get("raw_label", ""))
        if raw_label and raw_label != label:
            label = f"{label} ({raw_label})"
        pct = region.get("percent")
        if pct is not None:
            value = f"{value} ({localize_decimal(f'{pct:.1f}')}%)"

        font_label = _font(8)
        font_value = _font(9, QFont.Weight.Bold)
        fm_label = QFontMetrics(font_label)
        fm_value = QFontMetrics(font_value)
        # The tooltip is the one place a full name can be read, so it may use the whole chart width.
        text_w = max(60, chart_rect.width() - 28)
        label = fm_label.elidedText(label, Qt.TextElideMode.ElideMiddle, text_w)
        value = fm_value.elidedText(value, Qt.TextElideMode.ElideRight, text_w)

        w = max(fm_label.horizontalAdvance(label), fm_value.horizontalAdvance(value)) + 20
        h = fm_label.height() + fm_value.height() + 14
        anchor = region.get("anchor", self._cursor_pos)
        x = anchor.x() + 12
        y = anchor.y() - h - 10
        if x + w > chart_rect.right():
            x = anchor.x() - w - 12
        if x < chart_rect.left():
            x = chart_rect.left()
        if y < chart_rect.top():
            y = anchor.y() + 12
        if y + h > chart_rect.bottom():
            y = chart_rect.bottom() - h

        box = QRect(int(x), int(y), int(w), h)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#383838"), 1))
        painter.setBrush(QBrush(QColor("#202020")))
        painter.drawRoundedRect(box, 6, 6)
        painter.setFont(font_label)
        painter.setPen(QColor(_TEXT_2))
        painter.drawText(
            box.left() + 10, box.top() + 6, box.width() - 20, fm_label.height(),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            label,
        )
        painter.setFont(font_value)
        painter.setPen(QColor(_TEXT))
        painter.drawText(
            box.left() + 10, box.top() + 8 + fm_label.height(), box.width() - 20, fm_value.height(),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            value,
        )
        painter.restore()

    def _draw_empty(self, painter, rect):
        font = _font(9)
        painter.setFont(font)
        painter.setPen(QColor(_TEXT_3))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, QCoreApplication.translate("ChartWidget", "No data"))

    def _draw_y_axis(self, painter, rect, top, bottom, lo, hi, fm):
        """Draw min / mid / max tick labels and gridlines; return the x where the plot starts."""
        ticks = [lo, (lo + hi) / 2, hi]
        texts = [self._format_value(t) for t in ticks]
        gutter = max(fm.horizontalAdvance(t) for t in texts) + 6
        left = rect.left() + gutter
        for tick, text in zip(ticks, texts):
            y = int(bottom - (tick - lo) / ((hi - lo) or 1) * (bottom - top))
            painter.setPen(QPen(QColor(_BORDER), 1, Qt.PenStyle.DashLine))
            painter.drawLine(left, y, rect.right(), y)
            painter.setPen(QColor(_TEXT_3))
            painter.drawText(rect.left(), y - fm.height() // 2, gutter - 6, fm.height(),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)
        return left

    def _draw_bar(self, painter, rect, bars):
        font = _font(8)
        fm = QFontMetrics(font)
        painter.setFont(font)
        lh = fm.height()
        values = [b["value"] for b in bars]
        # Zero is always on the scale, so negative bars hang below it instead of leaving the card.
        lo, hi = min(0, min(values)), max(0, max(values))
        span = (hi - lo) or 1
        top = rect.top() + lh + 2
        bottom = rect.bottom() - lh - 6 - (lh + 2 if lo < 0 else 0)
        chart_h = bottom - top
        left = self._draw_y_axis(painter, rect, top, bottom, lo, hi, fm)
        zero_y = int(bottom - (0 - lo) / span * chart_h)
        n = len(bars)
        slot_w = (rect.right() - left) / n
        bar_w = max(4, int(slot_w * 0.62))

        painter.setPen(QPen(QColor(_BORDER), 1))
        painter.drawLine(left, zero_y, rect.right(), zero_y)

        active = self._active_index()
        for i, item in enumerate(bars):
            slot_x = int(left + i * slot_w)
            x = int(slot_x + (slot_w - bar_w) / 2)
            y = int(bottom - (item["value"] - lo) / span * chart_h)
            bar_top, bar_h = min(y, zero_y), abs(zero_y - y)

            color = self._color_at(i, len(bars))
            # Slightly brighter on hover/pin for a quick visual feedback
            if i == active:
                color = color.lighter(140)
            painter.fillRect(x, bar_top, bar_w, bar_h, color)

            # Value outside the bar, and only when it fits the slot: a clipped number reads as another number.
            val_str = self._format_value(item["value"])
            if fm.horizontalAdvance(val_str) <= slot_w - 2:
                painter.setPen(QColor(_TEXT_2))
                val_y = bar_top - lh - 1 if item["value"] >= 0 else bar_top + bar_h + 1
                painter.drawText(slot_x, val_y, int(slot_w), lh, Qt.AlignmentFlag.AlignCenter, val_str)

            lbl = fm.elidedText(str(item.get("label", "")), Qt.TextElideMode.ElideRight, max(12, int(slot_w)))
            painter.setPen(QColor(_TEXT_3))
            painter.drawText(slot_x, rect.bottom() - lh, int(slot_w), lh, Qt.AlignmentFlag.AlignCenter, lbl)

            # Hit region spans the full slot (not just the bar) so users
            # can hover the label too.
            self._add_hit_region(
                kind="bar",
                rect=QRect(slot_x, rect.top(), int(slot_w), rect.height()),
                label=str(item.get("label", "")),
                raw_label=str(item.get("raw_label", "")),
                value=item["value"],
                anchor=QPoint(x + bar_w // 2, bar_top),
            )

    def _active_index(self):
        return self._pinned_index if self._pinned_index >= 0 else self._hover_index

    def _draw_hbar(self, painter, rect, bars):
        values = [b["value"] for b in bars]
        lo, hi = min(0, min(values)), max(0, max(values))
        span = (hi - lo) or 1
        font = _font(8)
        fm = QFontMetrics(font)
        painter.setFont(font)
        # +12, not +10: advances are rounded, and a label a fraction wider than its box would be elided.
        label_w = min(rect.width() // 3, max(fm.horizontalAdvance(str(b.get("label", ""))) for b in bars) + 12)
        value_w = max(fm.horizontalAdvance(self._format_value(v)) for v in values) + 8
        track = max(1, rect.width() - label_w - value_w)
        row_h = rect.height() / len(bars)
        bar_h = max(4, int(row_h * 0.62))
        x0 = rect.left() + label_w
        zero_x = int(x0 + (0 - lo) / span * track)
        active = self._active_index()

        for i, item in enumerate(bars):
            top = int(rect.top() + i * row_h)
            y = top + int((row_h - bar_h) / 2)
            x = int(x0 + (item["value"] - lo) / span * track)
            bar_left, w = min(x, zero_x), abs(x - zero_x)
            color = self._color_at(i, len(bars))
            if i == active:
                color = color.lighter(140)
            painter.fillRect(bar_left, y, w, bar_h, color)

            lbl = fm.elidedText(str(item.get("label", "")), Qt.TextElideMode.ElideRight, label_w - 10)
            painter.setPen(QColor(_TEXT_3))
            painter.drawText(rect.left(), top, label_w - 10, int(row_h),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, lbl)
            painter.setPen(QColor(_TEXT_2))
            painter.drawText(max(x, zero_x) + 4, top, value_w, int(row_h),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             self._format_value(item["value"]))
            # The whole row is hoverable: an elided label is read in the tooltip.
            self._add_hit_region(
                kind="bar",
                rect=QRect(rect.left(), y, rect.width(), bar_h),
                label=str(item.get("label", "")),
                raw_label=str(item.get("raw_label", "")),
                value=item["value"],
                anchor=QPoint(max(x, zero_x), y),
            )
        if lo < 0:
            painter.setPen(QPen(QColor(_BORDER), 1))
            painter.drawLine(zero_x, rect.top(), zero_x, rect.bottom())

    def _draw_scatter(self, painter, rect, pts):
        xs = [p["x"] for p in pts]
        ys = [p["y"] for p in pts]
        xmin, xmax = min(xs), max(xs)
        ymin, ymax = min(ys), max(ys)
        if xmin == xmax:
            xmin, xmax = xmin - 1, xmax + 1
        if ymin == ymax:
            ymin, ymax = ymin - 1, ymax + 1

        font = _font(8)
        fm = QFontMetrics(font)
        painter.setFont(font)
        lh = fm.height()
        x_name = str(self.chart_data.get("x_label") or "x")
        y_name = str(self.chart_data.get("y_label") or "y")
        y_ticks = [ymin, (ymin + ymax) / 2, ymax]
        gutter = max(fm.horizontalAdvance(self._format_value(float(v))) for v in y_ticks) + 6
        plot = rect.adjusted(gutter, lh + lh // 2 + 4, -8, -(lh + 6))  # axis name, then half a tick label

        def px(v):
            return plot.left() + (v - xmin) / (xmax - xmin) * plot.width()

        def py(v):
            return plot.bottom() - (v - ymin) / (ymax - ymin) * plot.height()

        painter.setPen(QPen(QColor(_BORDER), 1, Qt.PenStyle.DashLine))
        for v in y_ticks[1:]:
            painter.drawLine(plot.left(), int(py(v)), plot.right(), int(py(v)))
        painter.setPen(QPen(QColor(_BORDER), 1))
        painter.drawLine(plot.left(), plot.bottom(), plot.right(), plot.bottom())
        painter.drawLine(plot.left(), plot.top(), plot.left(), plot.bottom())

        painter.setPen(QColor(_TEXT_3))
        # Axis names: y above its axis, x at the far end of its axis.
        painter.drawText(rect.left(), rect.top(), rect.width(), lh,
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         fm.elidedText(y_name, Qt.TextElideMode.ElideRight, rect.width() // 2))
        painter.drawText(plot.left(), plot.bottom() - lh - 2, plot.width(), lh,
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                         fm.elidedText(x_name, Qt.TextElideMode.ElideRight, plot.width() // 2))
        for v in y_ticks:
            painter.drawText(rect.left(), int(py(v)) - lh // 2, gutter - 6, lh,
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                             self._format_value(float(v)))
        x_ticks = [(xmin, Qt.AlignmentFlag.AlignLeft), ((xmin + xmax) / 2, Qt.AlignmentFlag.AlignHCenter),
                   (xmax, Qt.AlignmentFlag.AlignRight)]
        tick_w = max(fm.horizontalAdvance(self._format_value(float(v))) for v, _ in x_ticks)
        if tick_w * 3 + 16 > plot.width():
            del x_ticks[1]  # three would run into each other
        for v, align in x_ticks:
            x = int(px(v))
            box_x = {Qt.AlignmentFlag.AlignLeft: x, Qt.AlignmentFlag.AlignRight: x - tick_w}.get(align, x - tick_w // 2)
            painter.drawText(box_x, plot.bottom() + 4, tick_w, lh, align | Qt.AlignmentFlag.AlignVCenter,
                             self._format_value(float(v)))

        base = self._color_at(0, 1)
        active = self._active_index()
        painter.setPen(Qt.PenStyle.NoPen)
        for i, p in enumerate(pts):
            x, y = int(px(p["x"])), int(py(p["y"]))
            color = QColor(base)
            color.setAlpha(255 if i == active else 190)
            painter.setBrush(QBrush(color))
            r = 5 if i == active else 3
            painter.drawEllipse(x - r, y - r, r * 2, r * 2)
            self._add_hit_region(
                kind="line",
                rect=QRect(x - 6, y - 6, 12, 12),
                label=str(
                    p.get("label", QCoreApplication.translate("ChartWidget", "pt {number}").format(number=i + 1))
                ),
                value=f"{x_name} {self._format_value(p['x'])}; {y_name} {self._format_value(p['y'])}",
                anchor=QPoint(x, y),
            )

    def _draw_sankey(self, painter, rect, rows):
        links = [{"source": str(d["source"]), "target": str(d["target"]), "value": d["value"]} for d in rows]
        nodes = list(dict.fromkeys(n for d in links for n in (d["source"], d["target"])))

        # Column = longest path from a root; capped passes so cycles can't spin forever.
        depth = dict.fromkeys(nodes, 0)
        looped = any(d["source"] == d["target"] for d in links)
        for _ in range(len(nodes) + 1):
            changed = False
            for d in links:
                if not looped and depth[d["target"]] <= depth[d["source"]]:
                    depth[d["target"]] = depth[d["source"]] + 1
                    changed = True
            if not changed:
                break
        else:
            looped = True
        if looped:
            # A from→to matrix (land cover A→B and B→A, unchanged A→A): the same name is a
            # different node on each side, so sources go left and targets right.
            links = [{"source": (0, d["source"]), "target": (1, d["target"]), "value": d["value"]} for d in links]
            nodes = list(dict.fromkeys(n for d in links for n in (d["source"], d["target"])))
            depth = {n: n[0] for n in nodes}

        def name(node):
            return node[1] if isinstance(node, tuple) else node

        n_cols = max(depth.values()) + 1
        inflow = dict.fromkeys(nodes, 0)
        outflow = dict.fromkeys(nodes, 0)
        for d in links:
            outflow[d["source"]] += d["value"]
            inflow[d["target"]] += d["value"]
        size = {n: max(inflow[n], outflow[n]) for n in nodes}
        columns = [[n for n in nodes if depth[n] == c] for c in range(n_cols)]

        gap, node_w = 8, 10
        k = min((rect.height() - gap * (len(col) - 1)) / sum(size[n] for n in col) for col in columns if col)
        k = max(k, 0.0)
        x_step = (rect.width() - node_w) / max(n_cols - 1, 1)
        node_rect = {}
        for c, col in enumerate(columns):
            used = sum(size[n] for n in col) * k + gap * max(len(col) - 1, 0)
            y = rect.top() + (rect.height() - used) / 2
            for n in col:
                h = max(size[n] * k, 1.0)
                node_rect[n] = QRectF(rect.left() + c * x_step, y, node_w, h)
                y += h + gap

        # Stack flows at each node, ordered by the far end's height to limit crossings.
        out_y, in_y = {}, {}
        cursor = {n: node_rect[n].top() for n in nodes}
        for i in sorted(range(len(links)), key=lambda i: node_rect[links[i]["target"]].top()):
            out_y[i] = cursor[links[i]["source"]]
            cursor[links[i]["source"]] += links[i]["value"] * k
        cursor = {n: node_rect[n].top() for n in nodes}
        for i in sorted(range(len(links)), key=lambda i: node_rect[links[i]["source"]].top()):
            in_y[i] = cursor[links[i]["target"]]
            cursor[links[i]["target"]] += links[i]["value"] * k

        active = self._active_index()
        node_color = {n: self._color_at(j, len(nodes), categorical=True) for j, n in enumerate(nodes)}
        for i, d in enumerate(links):
            x0 = node_rect[d["source"]].right()
            x1 = node_rect[d["target"]].left()
            y0, y1, th = out_y[i], in_y[i], d["value"] * k
            mx = (x0 + x1) / 2
            path = QPainterPath(QPointF(x0, y0))
            path.cubicTo(mx, y0, mx, y1, x1, y1)
            path.lineTo(x1, y1 + th)
            path.cubicTo(mx, y1 + th, mx, y0 + th, x0, y0 + th)
            path.closeSubpath()
            color = QColor(node_color[d["source"]])
            color.setAlpha(200 if i == active else 95)
            painter.fillPath(path, color)
            self._add_hit_region(
                kind="path",
                path=path,
                label=f"{name(d['source'])} → {name(d['target'])}",
                value=d["value"],
                percent=d["value"] / outflow[d["source"]] * 100,
                anchor=path.pointAtPercent(0.5).toPoint(),
            )

        font = _font(8)
        fm = QFontMetrics(font)
        painter.setFont(font)
        lh = fm.height()
        gap_w = x_step - node_w
        for c, col in enumerate(columns):
            # The last column labels leftwards into the gap its neighbour labels rightwards into: half each.
            label_w = max(20, int(gap_w - 12 if c < n_cols - 2 else gap_w / 2 - 8))
            label_bottom = rect.top() - lh
            for n in col:
                r = node_rect[n]
                idx = len(self._hit_regions)
                color = node_color[n].lighter(140) if idx == active else node_color[n]
                painter.fillRect(r, color)
                self._add_hit_region(
                    kind="bar",
                    rect=r.toRect(),
                    label=name(n),
                    value=size[n],
                    anchor=QPoint(int(r.right()), int(r.top())),
                )
                text_top = r.center().y() - lh / 2
                if text_top < label_bottom:
                    continue  # would print over the label above; the tooltip still names the node
                label_bottom = text_top + lh
                lbl = fm.elidedText(name(n), Qt.TextElideMode.ElideRight, label_w)
                painter.setPen(QColor(_TEXT))
                if c == n_cols - 1:
                    text_rect = QRectF(r.left() - 6 - label_w, text_top, label_w, lh)
                    align = Qt.AlignmentFlag.AlignRight
                else:
                    text_rect = QRectF(r.right() + 6, text_top, label_w, lh)
                    align = Qt.AlignmentFlag.AlignLeft
                painter.drawText(text_rect, align | Qt.AlignmentFlag.AlignVCenter, lbl)

    def _draw_line(self, painter, rect, pts):
        font = _font(8)
        fm = QFontMetrics(font)
        painter.setFont(font)
        lh = fm.height()
        values = [p["value"] for p in pts]
        lo, hi = min(0, min(values)), max(0, max(values))
        span = (hi - lo) or 1
        top = rect.top() + 6
        bottom = rect.bottom() - lh - 6
        left = self._draw_y_axis(painter, rect, top, bottom, lo, hi, fm)
        right = rect.right() - 6
        zero_y = int(bottom - (0 - lo) / span * (bottom - top))

        painter.setPen(QPen(QColor(_BORDER), 1))
        painter.drawLine(left, zero_y, right, zero_y)
        painter.drawLine(left, top, left, bottom)

        n = len(pts)
        line_color = self._color_at(0, n)
        coords = []
        for i, item in enumerate(pts):
            # A lone point sits mid-plot instead of leaving the card blank.
            x = int(left + i * (right - left) / (n - 1)) if n > 1 else (left + right) // 2
            coords.append((x, int(bottom - (item["value"] - lo) / span * (bottom - top))))

        # Fill area between the line and zero
        if n >= 2:
            fill_color = QColor(line_color)
            fill_color.setAlpha(40)
            poly_pts = [QPoint(coords[0][0], zero_y)]
            for x, y in coords:
                poly_pts.append(QPoint(x, y))
            poly_pts.append(QPoint(coords[-1][0], zero_y))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(fill_color))
            painter.drawPolygon(QPolygon(poly_pts))

        pen = QPen(line_color, 2)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for i in range(1, n):
            painter.drawLine(
                coords[i - 1][0], coords[i - 1][1],
                coords[i][0], coords[i][1]
            )

        # Draw points and record hit regions. The hit region is a generous
        # 12px circle around each point so users don't have to be pixel-
        # perfect.
        active = self._active_index()
        painter.setBrush(QBrush(line_color))
        for i, ((x, y), item) in enumerate(zip(coords, pts)):
            r = 5 if i == active else 3
            painter.drawEllipse(x - r, y - r, r * 2, r * 2)
            hit = QRect(x - 8, y - 8, 16, 16)
            self._add_hit_region(
                kind="line",
                rect=hit,
                label=str(
                    item.get("label", QCoreApplication.translate("ChartWidget", "pt {number}").format(number=i + 1))
                ),
                raw_label=str(item.get("raw_label", "")),
                value=item["value"],
                anchor=QPoint(x, y),
            )

        # First / middle / last category under the axis.
        shown = sorted({0, n // 2, n - 1})
        label_w = max(12, int((right - left) / len(shown)) - 6)
        painter.setPen(QColor(_TEXT_3))
        for i in shown:
            lbl = fm.elidedText(str(pts[i].get("label", "")), Qt.TextElideMode.ElideRight, label_w)
            x = coords[i][0]
            if i == 0 and n > 1:
                box_x, align = x, Qt.AlignmentFlag.AlignLeft
            elif i == n - 1 and n > 1:
                box_x, align = x - label_w, Qt.AlignmentFlag.AlignRight
            else:
                box_x, align = x - label_w // 2, Qt.AlignmentFlag.AlignHCenter
            painter.drawText(box_x, rect.bottom() - lh, label_w, lh, align | Qt.AlignmentFlag.AlignVCenter, lbl)

    def _draw_pie(self, painter, rect, items):
        total = sum(item["value"] for item in items)
        # Percentages are shares of ALL rows; what does not get its own slice is folded into "Other".
        slices = [
            (str(d.get("label", "")), str(d.get("raw_label", "")), d["value"], None) for d in items[:_PIE_SLICES]
        ]
        if len(items) > _PIE_SLICES:
            rest = items[_PIE_SLICES - 1:]
            slices[_PIE_SLICES - 1:] = [(
                QCoreApplication.translate("ChartWidget", "Other ({count})").format(count=len(rest)), "",
                sum(d["value"] for d in rest), QColor(_TEXT_3),
            )]

        font = _font(8)
        fm = QFontMetrics(font)
        painter.setFont(font)
        row_h = fs(18)
        percents = [localize_decimal(f"{value / total * 100:.1f}") + "%" for _, _, value, _ in slices]
        pct_w = max(fm.horizontalAdvance(p) for p in percents) + 8
        if self._legend_below():
            legend = QRect(rect.left(), rect.bottom() - row_h * len(slices), rect.width(), row_h * len(slices))
            pie_rect = rect.adjusted(0, 0, 0, -legend.height() - 8)
        else:
            legend_w = min(
                max(fm.horizontalAdvance(label) for label, _, _, _ in slices) + 16 + pct_w, int(rect.width() * 0.45)
            )
            legend = QRect(rect.right() - legend_w, rect.top() + 8, legend_w, rect.height() - 8)
            pie_rect = rect.adjusted(0, 0, -legend_w - 8, 0)

        cx = pie_rect.left() + pie_rect.width() // 2
        cy = pie_rect.top() + pie_rect.height() // 2
        r = min(pie_rect.width(), pie_rect.height()) // 2 - 4
        hole_r = int(r * 0.4)

        active = self._active_index()

        from math import cos, sin, radians
        start = 0
        colors = []
        for i, (label, raw_label, value, fixed_color) in enumerate(slices):
            # The last slice closes the circle exactly; rounding each span would leave a sliver.
            span = 360 * 16 - start if i == len(slices) - 1 else int((value / total) * 360 * 16)
            color = fixed_color or self._color_at(i, len(slices), categorical=True)
            if i == active:
                color = color.lighter(140)
            colors.append(color)
            painter.setBrush(QBrush(color))
            painter.setPen(QPen(QColor(_SURFACE), 2))
            painter.drawPie(cx - r, cy - r, r * 2, r * 2, start, span)

            mid_angle = (start + span / 2) / 16.0  # back to degrees
            mx = int(cx + (r * 0.7) * cos(radians(mid_angle)))
            my = int(cy - (r * 0.7) * sin(radians(mid_angle)))
            self._add_hit_region(
                kind="pie",
                rect=QRect(cx - r, cy - r, r * 2, r * 2),
                center=QPoint(cx, cy),
                radius=r,
                hole_radius=hole_r,
                start_deg=start / 16.0,
                end_deg=(start + span) / 16.0,
                label=label,
                raw_label=raw_label,
                value=value,
                percent=(value / total) * 100,
                anchor=QPoint(mx, my),
            )

            start += span

        # Donut hole
        painter.setBrush(QBrush(QColor(_SURFACE)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(cx - hole_r, cy - hole_r, hole_r * 2, hole_r * 2)

        # Center label: category count or single label, when it fits the hole
        if len(items) > 1:
            center_text = QCoreApplication.translate("ChartWidget", "%n categories", None, len(items))
        else:
            center_text = fm.elidedText(slices[0][0], Qt.TextElideMode.ElideRight, hole_r * 2 - 4)
        if center_text and fm.horizontalAdvance(center_text) <= hole_r * 2 - 4:
            painter.setPen(QColor(_TEXT_2))
            painter.drawText(
                cx - hole_r, cy - hole_r, hole_r * 2, hole_r * 2,
                Qt.AlignmentFlag.AlignCenter, center_text
            )

        # Legend: swatch, name, share.
        for i, (label, _, _, _) in enumerate(slices):
            top = legend.top() + i * row_h
            painter.fillRect(legend.left(), top + (row_h - 10) // 2, 10, 10, colors[i])
            painter.setPen(QColor(_TEXT_2))
            painter.drawText(
                legend.left() + 14, top, legend.width() - 14 - pct_w, row_h,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm.elidedText(label, Qt.TextElideMode.ElideRight, max(20, legend.width() - 14 - pct_w)),
            )
            painter.setPen(QColor(_TEXT_3))
            painter.drawText(
                legend.right() - pct_w, top, pct_w, row_h,
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, percents[i],
            )

    # ── Interaction ──────────────────────────────────────────────────────

    def _index_at(self, pos):
        """Return the index of the hit region under pos, or -1."""
        for i, region in enumerate(self._hit_regions):
            if region.get("kind") == "pie":
                if self._pie_region_contains(region, pos):
                    return i
                continue
            if region.get("kind") == "path":
                if region["path"].contains(QPointF(pos)):
                    return i
                continue
            if region["rect"].contains(pos):
                return i
        return -1

    def _pie_region_contains(self, region, pos):
        from math import atan2, degrees, hypot

        center = region["center"]
        dx = pos.x() - center.x()
        dy = pos.y() - center.y()
        distance = hypot(dx, dy)
        if distance < region["hole_radius"] or distance > region["radius"]:
            return False
        angle = (-degrees(atan2(dy, dx))) % 360
        start = region["start_deg"] % 360
        end = region["end_deg"] % 360
        if start <= end and region["end_deg"] - region["start_deg"] < 360:
            return start <= angle <= end
        return angle >= start or angle <= end

    def mouseMoveEvent(self, event):
        self._cursor_pos = event.pos()
        idx = self._index_at(event.pos())
        if idx != self._hover_index:
            self._hover_index = idx
            self.setCursor(Qt.CursorShape.PointingHandCursor if idx >= 0 else Qt.CursorShape.ArrowCursor)
            self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._cursor_pos = event.pos()
            idx = self._index_at(event.pos())
            if self._pinned_index == idx:
                self._pinned_index = -1
            elif idx >= 0:
                self._pinned_index = idx
            else:
                self._pinned_index = -1
            self.update()

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        menu.setStyleSheet(menu_qss())
        copy = menu.addAction(QCoreApplication.translate("ChartWidget", "Copy data"))
        save = menu.addAction(QCoreApplication.translate("ChartWidget", "Save chart (PNG)"))
        chosen = menu.exec(event.globalPos())
        if chosen is copy:
            self._copy_data()
        elif chosen is save:
            self._save()

    def _copy_data(self):
        # Copy the underlying data as TSV to the clipboard. Convenient
        # for the user to drop into a spreadsheet or note.
        items = [d for d in self.data if isinstance(d, dict)]
        keys = list(dict.fromkeys(k for d in items for k in d))
        if items:
            rows = ["\t".join(keys)] + ["\t".join(str(d.get(k, "")) for k in keys) for d in items]
            QGuiApplication.clipboard().setText("\n".join(rows))

    def keyPressEvent(self, event):
        count = len(self._hit_regions)
        forward = event.key() in (Qt.Key.Key_Right, Qt.Key.Key_Down)
        if count and (forward or event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Up)):
            if self._pinned_index < 0:
                self._pinned_index = 0 if forward else count - 1
            else:
                self._pinned_index = (self._pinned_index + (1 if forward else -1)) % count
            self.update()
        elif event.key() == Qt.Key.Key_Escape and self._pinned_index != -1:
            self._pinned_index = -1
            self.update()
        else:
            super().keyPressEvent(event)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.update()

    def leaveEvent(self, event):
        if self._hover_index != -1:
            self._hover_index = -1
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()

    def mouseDoubleClickEvent(self, event):
        if self._pinned_index != -1:
            self._pinned_index = -1
            self.update()
