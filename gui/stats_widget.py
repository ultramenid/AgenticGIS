"""Statistics card widget — dark palette to match chat theme.

Shows key metrics in styled card format within the chat.
"""

from qgis.PyQt.QtCore import QCoreApplication, Qt
from qgis.PyQt.QtGui import QFont
from qgis.PyQt.QtWidgets import (
    QFrame,
    QGridLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
)

from .downloadable import ElidedLabel, HoverDownloadButton, button_size, save_csv, _safe_name
from .formatting import format_number
from .theme import (
    fs,
    ui_font,
    DOCK_SURFACE as _SURFACE,
    DOCK_BORDER as _BORDER,
    DOCK_TEXT as _TEXT,
    DOCK_TEXT_2 as _TEXT_2,
    DOCK_TEXT_3 as _TEXT_3,
)

# Design tokens — darker, softer (match chat_dock.py)


class StatsWidget(QFrame):
    """Card displaying layer statistics in a grid layout."""

    def __init__(self, stats_data, parent=None):
        super().__init__(parent)
        # Support both {"statistics": {...}} and the stats dict directly
        if "statistics" in stats_data:
            self.stats_data = stats_data["statistics"]
        else:
            self.stats_data = stats_data
        self._build_ui()

    def _build_ui(self):
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet(f"""
            StatsWidget {{
                background-color: {_SURFACE};
                border: 1px solid {_BORDER};
                border-radius: 12px;
            }}
        """)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        main_layout = QVBoxLayout(self)
        main_layout.setSpacing(8)
        main_layout.setContentsMargins(14, 12, 14, 12)

        layer_name = self.stats_data.get("layer_name", QCoreApplication.translate("StatsWidget", "Layer"))
        field = self.stats_data.get("field")
        # The min/max/mean below describe one field, so name it next to the layer.
        title = ElidedLabel(f"{layer_name} · {field}" if field else layer_name, Qt.TextElideMode.ElideMiddle)
        title.setFont(ui_font(13, QFont.Weight.DemiBold))
        title.setStyleSheet(f"color: {_TEXT}; background: transparent;")
        title.setContentsMargins(0, 0, button_size(), 0)  # keep clear of the save button
        main_layout.addWidget(title)

        self._grid = QGridLayout()
        self._grid.setSpacing(6)

        stats_list = []
        self._stats_rows = []

        def add_stat(export_label, display_label, value, text=None):
            # Stable CSV metric captions and numbers are part of the export.
            self._stats_rows.append((export_label, str(value) if text is None else text))
            stats_list.append((display_label, format_number(value)))
        total_features = self.stats_data.get("total_features")
        if total_features is not None:
            add_stat("Features", QCoreApplication.translate("StatsWidget", "Features"), total_features)
        crs = self.stats_data.get("crs")
        if crs:
            add_stat("CRS", QCoreApplication.translate("StatsWidget", "CRS"), crs)
        geometry_type = self.stats_data.get("geometry_type")
        if geometry_type is not None:
            # Live results carry the Qgis enum, restored sessions an int or the enum's name.
            geometry_type = getattr(geometry_type, "value", geometry_type)
            if isinstance(geometry_type, str):
                geometry_type = {"Point": 0, "Line": 1, "Polygon": 2, "Unknown": 3, "Null": 4}.get(
                    geometry_type.rsplit(".", 1)[-1], geometry_type
                )
            type_names = {0: "Point", 1: "LineString", 2: "Polygon", 3: "Unknown", 4: "No geometry"}
            display_types = {
                0: QCoreApplication.translate("StatsWidget", "Point"),
                1: QCoreApplication.translate("StatsWidget", "LineString"),
                2: QCoreApplication.translate("StatsWidget", "Polygon"),
                3: QCoreApplication.translate("StatsWidget", "Unknown"),
                4: QCoreApplication.translate("StatsWidget", "No geometry"),
            }
            value = type_names.get(geometry_type, f"Type {geometry_type}")
            self._stats_rows.append(("Geometry", value))
            display_value = display_types.get(geometry_type) or QCoreApplication.translate(
                "StatsWidget", "Type {number}"
            ).format(number=geometry_type)
            stats_list.append((QCoreApplication.translate("StatsWidget", "Geometry"), display_value))
        distinct = self.stats_data.get("distinct_count")
        if distinct is not None:
            add_stat("Distinct", QCoreApplication.translate("StatsWidget", "Distinct"), distinct)
        null_count = self.stats_data.get("null_count")
        if null_count is not None:
            add_stat("Null", QCoreApplication.translate("StatsWidget", "Null"), null_count)
        min_val = self.stats_data.get("min")
        if min_val is not None:
            add_stat("Min", QCoreApplication.translate("StatsWidget", "Min"), min_val)
        max_val = self.stats_data.get("max")
        if max_val is not None:
            add_stat("Max", QCoreApplication.translate("StatsWidget", "Max"), max_val)
        mean_val = self.stats_data.get("mean")
        if mean_val is not None:
            add_stat("Mean", QCoreApplication.translate("StatsWidget", "Mean"), mean_val, f"{mean_val:.2f}")
        sum_val = self.stats_data.get("sum")
        if sum_val is not None:
            add_stat("Sum", QCoreApplication.translate("StatsWidget", "Sum"), sum_val)
        stdev_val = self.stats_data.get("stdev")
        if stdev_val is not None:
            add_stat("StdDev", QCoreApplication.translate("StatsWidget", "StdDev"), stdev_val, f"{stdev_val:.2f}")

        self._tiles = [self._create_stat_card(label, value) for label, value in stats_list]
        self._cols = 0
        self._regrid(2)
        main_layout.addLayout(self._grid)

        note = ""
        if not stats_list:
            note = QCoreApplication.translate("StatsWidget", "No statistics available.")
        elif self.stats_data.get("truncated") and self.stats_data.get("scanned_features"):
            note = QCoreApplication.translate(
                "StatsWidget", "Based on the first {scanned} of {total} features."
            ).format(
                scanned=format_number(self.stats_data["scanned_features"]),
                total=format_number(total_features) if total_features is not None else "?",
            )
        if note:
            note_label = QLabel(note)
            note_label.setWordWrap(True)
            note_label.setStyleSheet(f"color: {_TEXT_3}; font-size: {fs(11)}px; background: transparent;")
            main_layout.addWidget(note_label)

        # Save the metrics as CSV.
        HoverDownloadButton(
            self, self._save, tooltip=QCoreApplication.translate("StatsWidget", "Save stats (CSV)"), persistent=True
        )

    def _regrid(self, cols):
        if cols == self._cols:
            return
        self._cols = cols
        for i, tile in enumerate(self._tiles):
            self._grid.removeWidget(tile)
            self._grid.addWidget(tile, i // cols, i % cols)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Two tiles side by side cut long numbers short in a narrow dock.
        self._regrid(1 if self.width() < fs(300) else 2)

    def _save(self):
        layer_name = self.stats_data.get("layer_name", "Layer")
        rows = [["Metric", "Value"]]
        if self.stats_data.get("field"):
            rows.append(["Field", str(self.stats_data["field"])])
        rows.extend([label, value] for label, value in self._stats_rows)
        return save_csv(self, rows, _safe_name(layer_name, "stats", ".csv"))

    def _create_stat_card(self, label, value):
        card = QFrame()
        card.setObjectName("statTile")  # scoped, or the border cascades onto the labels inside
        card.setFrameShape(QFrame.Shape.NoFrame)
        card.setStyleSheet(f"""
            QFrame#statTile {{
                background-color: {_SURFACE};
                border: 1px solid {_BORDER};
                border-radius: 6px;
            }}
        """)
        layout = QVBoxLayout(card)
        layout.setSpacing(2)
        layout.setContentsMargins(10, 8, 10, 8)

        label_widget = ElidedLabel(label)
        label_widget.setStyleSheet(
            f"color: {_TEXT_3}; font-size: {fs(9)}px; background: transparent;"
        )
        layout.addWidget(label_widget)

        value_widget = ElidedLabel(str(value))
        value_widget.setStyleSheet(
            f"color: {_TEXT_2}; font-size: {fs(14)}px; font-weight: 500; background: transparent;"
        )
        value_widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(value_widget)

        return card
