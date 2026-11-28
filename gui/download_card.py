"""Download card widget — shows a downloadable file from a tool result.

Rendered inline in the chat when a tool returns a result containing a file_path.
Displays filename, file type, and a download button.
"""

import os

from qgis.PyQt.QtCore import QCoreApplication, QFileInfo, Qt
from qgis.PyQt.QtGui import QFont
from qgis.PyQt.QtWidgets import (
    QFileIconProvider,
    QFrame,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
)

from .downloadable import ElidedLabel, HoverDownloadButton, button_size, save_file_copy
from .formatting import localize_decimal
from .theme import (
    fs,
    ui_font,
    DOCK_SURFACE as _SURFACE,
    DOCK_BORDER as _BORDER,
    DOCK_TEXT as _TEXT,
    DOCK_TEXT_2 as _TEXT_2,
    DOCK_TEXT_3 as _TEXT_3,
)


def _file_icon_label(path):
    """The platform's icon for this file type; where it has none, the extension as text."""
    label = QLabel()
    pixmap = QFileIconProvider().icon(QFileInfo(path)).pixmap(fs(20), fs(20)) if path else None
    if pixmap is not None and not pixmap.isNull():
        label.setPixmap(pixmap)
    else:
        label.setText(os.path.splitext(path)[-1].lstrip(".").upper()[:4])
        label.setStyleSheet(f"QLabel {{ color: {_TEXT_3}; font-size: {fs(10)}px; font-weight: 600; }}")
        label.setVisible(bool(label.text()))
    return label


def _human_size(path):
    try:
        size = os.path.getsize(path)
    except OSError:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{localize_decimal(f'{size:.1f}')} {unit}" if unit != "B" else f"{size} B"
        size /= 1024
    return f"{localize_decimal(f'{size:.1f}')} TB"


class DownloadWidget(QFrame):
    """Card showing a downloadable file with filename, type icon, and size."""

    def __init__(self, data, parent=None):
        super().__init__(parent)
        self._data = data
        file_path = data.get("file_path") or data.get("download_path") or ""
        self._file_path = file_path

        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet(f"""
            DownloadWidget {{
                background-color: {_SURFACE};
                border: 1px solid {_BORDER};
                border-radius: 12px;
            }}
        """)
        self.setMaximumWidth(600)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        # A temp file may be gone by the time an old session is reopened.
        exists = bool(file_path) and os.path.exists(file_path)

        # File info row
        info_row = QHBoxLayout()
        info_row.setSpacing(10)
        info_row.setContentsMargins(0, 0, button_size() if exists else 0, 0)  # keep clear of the download button

        info_row.addWidget(_file_icon_label(file_path))

        name = os.path.basename(file_path) or QCoreApplication.translate("DownloadCard", "Download")
        # Middle elision keeps the extension readable; the tooltip carries the full path.
        name_label = ElidedLabel(name, Qt.TextElideMode.ElideMiddle, tooltip=file_path or None)
        name_label.setFont(ui_font(13, QFont.Weight.DemiBold))
        name_label.setStyleSheet(
            f"color: {_TEXT if exists else _TEXT_3}; font-size: {fs(13)}px; background: transparent;"
        )
        info_row.addWidget(name_label, 1)

        size_label = QLabel(_human_size(file_path))
        size_label.setStyleSheet(
            f"color: {_TEXT_2}; font-size: {fs(11)}px; background: transparent;"
        )
        info_row.addWidget(size_label)

        layout.addLayout(info_row)

        # Description (optional)
        desc = data.get("description") or data.get("name") or ""
        if not exists:
            desc = QCoreApplication.translate("DownloadCard", "File no longer available")
        elif os.path.basename(file_path) in desc:
            desc = ""  # e.g. web_fetch's "Downloaded <name> (<n> bytes)" only repeats the card
        if desc:
            desc_label = QLabel(desc)
            desc_label.setTextFormat(Qt.TextFormat.PlainText)
            desc_label.setStyleSheet(
                f"color: {_TEXT_2}; font-size: {fs(11)}px; background: transparent;"
            )
            desc_label.setWordWrap(True)
            layout.addWidget(desc_label)

        # Download button
        if exists:
            HoverDownloadButton(
                self, self._save,
                tooltip=QCoreApplication.translate("DownloadCard", "Download file"),
                persistent=True,
            )

    def _save(self):
        if not self._file_path:
            return None
        name = os.path.basename(self._file_path)
        ext = os.path.splitext(name)[-1].lower()
        filter_map = {
            ".tif": "GeoTIFF (*.tif)", ".tiff": "GeoTIFF (*.tiff)",
            ".shp": "Shapefile (*.shp)", ".geojson": "GeoJSON (*.geojson)",
            ".gpkg": "GeoPackage (*.gpkg)", ".csv": "CSV (*.csv)",
            ".json": "JSON (*.json)", ".gif": "GIF (*.gif)",
            ".png": "PNG (*.png)", ".jpg": "JPEG (*.jpg)",
            ".txt": QCoreApplication.translate("DownloadCard", "Text (*.txt)"), ".md": "Markdown (*.md)",
        }
        filt = filter_map.get(ext, QCoreApplication.translate("DownloadCard", "File (*{ext})").format(ext=ext))
        return save_file_copy(self, self._file_path, name, filt)
