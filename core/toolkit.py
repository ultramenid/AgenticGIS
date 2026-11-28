"""The single source of QGIS capability that all agent backends drive.

Every method here assumes it is running on the QGIS **main thread**. Callers
on worker threads must wrap invocations in ``MainThreadExecutor.run_sync``.
``run_pyqgis`` is the catch-all that gives the agent access to every QGIS
feature and every installed plugin; the other methods are convenience/
introspection helpers that keep common requests cheap and reliable.

Cancellation
------------
A lightweight ``CancellationRegistry`` lives on the toolkit. Every top-level
worker call wraps its dispatch in a token that the Stop button (or a
``QgsFeedback`` created by QGIS's processing framework) can set. Tokens are
re-entrant and torn down in ``finally`` so a tool that succeeds still clears
its slot.
"""

import io
import math
import os
import re
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeoutError
from contextlib import redirect_stderr, redirect_stdout

from qgis.PyQt.QtCore import QCoreApplication, QThread
from qgis.core import Qgis
from qgis.core import (
    QgsApplication,
    QgsFeatureRequest,
    QgsMapLayer,
    QgsProject,
    QgsRasterLayer,
    QgsTask,
    QgsVectorLayer,
)

try:
    from qgis.core import QgsVectorLayerCache
except ImportError:
    QgsVectorLayerCache = None

try:
    from qgis.core import QgsProcessingParameterDefinition
except ImportError:
    QgsProcessingParameterDefinition = None

from ..backends.feedback import BackendFeedback, QT_TRANSLATE_NOOP
from .cancellation import CancellationRegistry as _CancellationRegistry
from .cancellation import cancel_requested as _cancel_requested
from .analysis_cache import AnalysisCache, layer_cache_token
from .dev_logging import log_event
from .layer_analysis import analyze_vector_layer
from .processing_param_check import build_unknown_params_error
from .processing_tasks import parameter_names, run_processing_algorithm_task
from .web_fetch_helpers import (
    is_binary_content,
    safe_filename_from_url,
    stream_response_to_file,
)


# ── Safe HTTP helpers (defense against non-HTTP(S) schemes) ──────────────

# web_fetch: head bytes read for binary sniffing, streaming chunk size,
# and the hard cap for binary downloads saved to disk.
_WEB_FETCH_SNIFF_BYTES = 8192
_WEB_FETCH_CHUNK_BYTES = 1024 * 1024
_WEB_FETCH_MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024  # 1 GB


def _on_main_thread():
    """True when the caller is on the Qt main (GUI) thread.

    ``QCoreApplication.processEvents()`` is only safe to call from the main
    thread; from a QgsTask worker it is a no-op at best and unsafe at worst.
    """
    try:
        from qgis.PyQt.QtWidgets import QApplication
        app = QApplication.instance()
        return app is not None and QThread.currentThread() == app.thread()
    except Exception:  # pragma: no cover
        return False


def _pump_events():
    """Pump the Qt event loop, but only when on the main thread."""
    if _on_main_thread():
        QCoreApplication.processEvents()


def _unique_layer_name(name):
    """Return a unique layer name by appending (2), (3), etc. if it already exists."""
    project = QgsProject.instance()
    existing_names = {layer.name() for layer in project.mapLayers().values()}
    if name not in existing_names:
        return name
    counter = 2
    while f"{name} ({counter})" in existing_names:
        counter += 1
    return f"{name} ({counter})"


def _safe_urlopen(request, **kwargs):
    """Wrap ``urllib.request.urlopen`` and reject non-HTTP(S) schemes.

    This prevents accidental ``file:/`` or custom-scheme access when
    user-provided URLs reach the HTTP layer (Bandit B310).
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    url = request.full_url if hasattr(request, "full_url") else str(request)
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise urllib.error.URLError(
            f"Refusing to open non-HTTP(S) URL: {parsed.scheme}://{parsed.netloc}"
        )
    return urllib.request.urlopen(request, **kwargs)  # nosec B310


def _safe_download(url, dest_path, timeout=60):
    """Download *url* to *dest_path* using only HTTP(S) schemes."""
    import shutil
    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, method="GET")
    with _safe_urlopen(req, timeout=timeout) as resp:  # nosec B310
        with open(dest_path, "wb") as fh:
            shutil.copyfileobj(resp, fh)


# --------------------------------------------------------------------------- #
# Cancellation                                                                 #
# --------------------------------------------------------------------------- #


def _make_qgs_feedback(event):
    """Build a ``QgsFeedback`` whose ``isCanceled`` mirrors ``event``.

    Every time the algorithm polls ``isCanceled`` we also pump the Qt event
    loop (throttled to ~50 ms) so the UI stays responsive during heavy
    geometry operations (clip, dissolve, buffer, …) that run on the main
    thread.  Falls back to ``None`` (and the caller does nothing) if QGIS
    isn't around.
    """
    if event is None:
        return None
    try:
        from qgis.core import QgsFeedback
    except Exception:  # pragma: no cover
        return None
    fb = QgsFeedback()
    _last_pump = [0.0]

    def _check_and_pump():
        now = time.monotonic()
        if now - _last_pump[0] >= 0.05:      # 50 ms throttle
            _last_pump[0] = now
            QCoreApplication.processEvents()
        return event.is_set()

    fb.isCanceled = _check_and_pump
    return fb


def _run_blocking_with_cancel(fn, is_canceled, timeout=120.0, timeout_msg="operation timed out"):
    """Run a blocking ``fn()`` in a worker thread while polling cancellation.

    Used inside ``QgsTask.run()`` for synchronous Earth Engine RPCs that have
    no native timeout. Returns ``(ok, value_or_error_msg)``:

    - ``(True, result)`` when ``fn`` returned within ``timeout``.
    - ``(False, "Cancelled by user")`` when ``is_canceled()`` became True.
    - ``(False, timeout_msg)`` when ``timeout`` elapsed.
    - ``(False, f"{type(exc).__name__}: {exc}")`` when ``fn`` raised.

    The executor is deliberately short-lived (one call, one thread).
    """
    with ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(fn)
        deadline = time.monotonic() + timeout
        while True:
            try:
                value = fut.result(timeout=0.1)
                return True, value
            except _FutureTimeoutError:
                pass
            except Exception as exc:  # noqa: BLE001 - fn raised
                return False, f"{type(exc).__name__}: {exc}"
            if is_canceled():
                return False, "Cancelled by user"
            if time.monotonic() > deadline:
                return False, timeout_msg


def _map_layer_type_name(layer):
    """Return 'vector', 'raster', or 'other' for a QgsMapLayer, compatible
    with both QGIS 3 (flat enum) and QGIS 4 (LayerType enum)."""
    try:
        layer_type = layer.type()
    except Exception:  # noqa: BLE001
        return "other"
    # QGIS 4: QgsMapLayer.LayerType.VectorLayer
    layer_type_cls = getattr(QgsMapLayer, "LayerType", None)
    if layer_type_cls is not None:
        if layer_type == getattr(layer_type_cls, "VectorLayer", None):
            return "vector"
        if layer_type == getattr(layer_type_cls, "RasterLayer", None):
            return "raster"
        return "other"
    # QGIS 3: flat constants QgsMapLayer.VectorLayer / QgsMapLayer.RasterLayer
    if layer_type == getattr(QgsMapLayer, "VectorLayer", None):
        return "vector"
    if layer_type == getattr(QgsMapLayer, "RasterLayer", None):
        return "raster"
    return "other"


_GEOMETRY_TYPE_NAMES = {0: "Point", 1: "LineString", 2: "Polygon"}


def _layer_brief(layer):
    # Guard every call: temporary/scratch layers can have a live Python wrapper
    # but a partially-freed C++ object, causing a segfault if accessed naively.
    try:
        info = {
            "id": layer.id(),
            "name": layer.name(),
            "type": _map_layer_type_name(layer),
            "crs": layer.crs().authid() if layer.crs().isValid() else None,
            "valid": layer.isValid(),
        }
    except RuntimeError:
        return {"ok": False, "id": "?", "name": "?", "valid": False,
                "error": "layer no longer available"}
    if isinstance(layer, QgsVectorLayer):
        try:
            info["feature_count"] = layer.featureCount()
        except Exception:
            info["feature_count"] = None
        try:
            geom_code = layer.geometryType()
            info["geometry_type"] = _GEOMETRY_TYPE_NAMES.get(geom_code, f"Unknown({geom_code})")
        except Exception:
            info["geometry_type"] = "unknown"
        try:
            info["selected_count"] = layer.selectedFeatureCount()
        except Exception:
            info["selected_count"] = 0
        try:
            info["field_names"] = [f.name() for f in layer.fields()]
        except Exception:
            info["field_names"] = []
    return info


def _require_vector_layer(layer_id):
    """Look up a layer by id and return it, or a structured error dict."""
    layer = QgsProject.instance().mapLayer(layer_id)
    if layer is None:
        return {"ok": False, "error": f"No layer with id {layer_id!r}"}
    if not isinstance(layer, QgsVectorLayer):
        return {"ok": False, "error": f"Layer {layer.name()!r} is not a vector layer"}
    return layer


def _no_geometry_flag():
    """Return the QGIS no-geometry feature request flag across QGIS versions."""
    # Qt6/QGIS4 uses scoped Qgis.FeatureRequestFlag.NoGeometry;
    # QGIS 3 uses the unscoped QgsFeatureRequest.NoGeometry.
    flag_enum = getattr(Qgis, "FeatureRequestFlag", None)
    if flag_enum is not None:
        val = getattr(flag_enum, "NoGeometry", None)
        if val is not None:
            return val
    return getattr(QgsFeatureRequest, "NoGeometry", None)


def _param_flag_optional():
    """Return the QGIS processing parameter FlagOptional across QGIS versions."""
    # Qt6/QGIS4 uses scoped Qgis.ProcessingParameterFlag.FlagOptional;
    # QGIS 3 uses the unscoped QgsProcessingParameterDefinition.FlagOptional.
    flag_enum = getattr(Qgis, "ProcessingParameterFlag", None)
    if flag_enum is not None:
        val = getattr(flag_enum, "FlagOptional", None)
        if val is not None:
            return val
    if QgsProcessingParameterDefinition is not None:
        return getattr(QgsProcessingParameterDefinition, "FlagOptional", 0)
    return 0


# Sentinel result for cancelled tool calls (a string so JSON-serialisable).
_CANCELLED_SENTINEL = "__cancelled__"
DEFAULT_FEATURE_SCAN_LIMIT = 100_000
EVENT_PUMP_INTERVAL = 100
# Timeout for background tool fallback to main-thread execution (seconds).
# Must be bounded so Stop button remains responsive.
_BG_TASK_FALLBACK_TIMEOUT = 30.0


def _task_can_cancel():
    """Return the task cancellation flag constant, compatible with both
    QGIS 3 (_task_can_cancel()) and QGIS 4 (Qgis.TaskFlag.CanCancel)."""
    # Try QGIS 4 style first
    qgis_task_flag = getattr(Qgis, "TaskFlag", None)
    if qgis_task_flag is not None:
        val = getattr(qgis_task_flag, "CanCancel", None)
        if val is not None:
            return val
    # Fall back to QGIS 3 style
    return getattr(QgsTask, "CanCancel", None)


# ── Google Earth Engine helpers ──────────────────────────────────────────
_gee_initialized = False
_GEE_AUTO_MAP_THRESHOLD_KM2 = 50000  # km² — auto-switch to 'map' above this


def _ensure_gee_initialized():
    """Idempotent Earth Engine initialization per QGIS session."""
    global _gee_initialized
    if _gee_initialized:
        return
    import ee
    ee.Initialize()
    _gee_initialized = True


def _is_blank_chart_label(value):
    if value is None:
        return True
    try:
        from qgis.core import NULL
        if value == NULL:
            return True
    except Exception:  # noqa: BLE001 # nosec B110
        pass
    return str(value).strip() == ""


def _chart_row(label, value, raw_label=None):
    row = {"label": str(label), "value": value}
    if raw_label is not None and str(raw_label) != str(label):
        row["raw_label"] = str(raw_label)
    return row


def _safe_feature_count(layer):
    """Feature count for vector layers; None when unknown/not applicable."""
    try:
        count = int(layer.featureCount())
    except (AttributeError, TypeError, ValueError):
        return None
    except Exception:  # noqa: BLE001 — counting must never break a result
        return None
    return count if count >= 0 else None


def _cleanup_gee_download(path):
    """Remove a GEE download temp file left behind by a failed/cancelled/timed-out task."""
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


# Chart types that need row shapes a layer field scan can't produce.
_DATA_ONLY_CHARTS = {
    "scatter": ("x", "y"),
    "sankey": ("source", "target", "value"),
}
_DATA_ONLY_ERROR = "chart_type {!r} needs data mode: pass data=[...] instead of layer_id"


def _chart_from_data(data, chart_type, colors, title):
    """Build a chart result from agent-supplied rows.

    Lets the agent chart numbers it already computed (e.g. inside vs
    outside counts) without fabricating a memory layer first. Rows are
    {label, value} for bar/hbar/line/pie, {x, y, label?} for scatter and
    {source, target, value} for sankey.
    """
    required = _DATA_ONLY_CHARTS.get(chart_type, ("label", "value"))
    if not isinstance(data, list) or not data:
        return {"ok": False, "error": f"data must be a non-empty list of {{{', '.join(required)}}} objects"}
    rows = []
    for item in data:
        if not isinstance(item, dict) or any(k not in item for k in required):
            return {"ok": False, "error": f"each data item for {chart_type} must have {', '.join(required)}"}
        row = {}
        for key in required:
            if key in ("label", "source", "target"):
                row[key] = str(item[key])
                continue
            num = _coerce_number(item[key])
            if num is None:
                return {"ok": False, "error": f"{key} for {item!r} is not numeric"}
            row[key] = int(num) if num.is_integer() else num
        if chart_type == "sankey" and row["value"] <= 0:
            return {"ok": False, "error": f"sankey value must be positive: {item!r}"}
        if chart_type == "scatter" and item.get("label") is not None:
            row["label"] = str(item["label"])
        rows.append(row)
    limit = {"scatter": 500, "sankey": 60}.get(chart_type, 20)
    result = {
        "ok": True,
        "chart_type": chart_type,
        "title": str(title) if title else BackendFeedback(QT_TRANSLATE_NOOP("ChartWidget", "Chart")),
        "data": rows[:limit],
        "truncated": len(rows) > limit,
        "total_rows": len(rows),
    }
    if colors:
        result["colors"] = colors
    return result


# Aggregation modes for create_chart. "count" tallies feature occurrences per
# category (the default, value_field not needed). The rest reduce a numeric
# value_field grouped by the category field — e.g. sum a per-feature area.
_CHART_AGGREGATES = ("count", "sum", "mean", "max", "min")


def _resolve_chart_aggregate(aggregate, value_field):
    """Validate the aggregate mode against value_field; return (mode, error).

    With no value_field the only meaningful mode is "count". With a value_field
    the default is "sum". Returns (None, error_message) on invalid input.
    """
    mode = (aggregate or ("sum" if value_field else "count")).lower()
    if mode not in _CHART_AGGREGATES:
        return None, (
            f"invalid aggregate {aggregate!r}: use one of "
            f"{', '.join(_CHART_AGGREGATES)}"
        )
    if mode != "count" and not value_field:
        return None, f"aggregate {mode!r} requires value_field"
    return mode, None


def _coerce_number(val):
    """Best-effort numeric coercion; None for blanks/non-numeric/non-finite values."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val) if isinstance(val, (int, float)) else float(str(val).strip())
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _new_chart_acc():
    return {"count": 0, "nsum": 0.0, "ncount": 0, "nmin": None, "nmax": None}


def _update_chart_acc(acc, num):
    """Fold one feature into a per-category accumulator. ``num`` is the
    coerced numeric value_field (or None when counting / value missing)."""
    acc["count"] += 1
    if num is not None:
        acc["nsum"] += num
        acc["ncount"] += 1
        acc["nmin"] = num if acc["nmin"] is None else min(acc["nmin"], num)
        acc["nmax"] = num if acc["nmax"] is None else max(acc["nmax"], num)


def _finalize_chart_data(groups, display_labels, aggregate):
    """Reduce per-category accumulators to sorted top-20 chart rows."""
    rows = []
    for key, acc in groups.items():
        if aggregate == "sum":
            value = acc["nsum"]
        elif aggregate == "mean":
            value = acc["nsum"] / acc["ncount"] if acc["ncount"] else 0
        elif aggregate == "max":
            value = acc["nmax"] if acc["nmax"] is not None else 0
        elif aggregate == "min":
            value = acc["nmin"] if acc["nmin"] is not None else 0
        else:  # count
            value = acc["count"]
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        rows.append((key, value))
    rows.sort(key=lambda kv: kv[1], reverse=True)
    return [
        _chart_row(display_labels.get(k, k), v, raw_label=k)
        for k, v in rows[:20]
    ]


_CHART_AGGREGATE_LABELS = {
    "sum": QT_TRANSLATE_NOOP("ChartWidget", "sum"),
    "mean": QT_TRANSLATE_NOOP("ChartWidget", "mean"),
    "max": QT_TRANSLATE_NOOP("ChartWidget", "max"),
    "min": QT_TRANSLATE_NOOP("ChartWidget", "min"),
}


def _chart_title(field_name, layer_name, value_field, aggregate):
    if value_field and aggregate != "count":
        return BackendFeedback(
            QT_TRANSLATE_NOOP("ChartWidget", "{aggregate} of {value} by {field} in {layer}"),
            aggregate=BackendFeedback(_CHART_AGGREGATE_LABELS[aggregate]),
            value=value_field, field=field_name, layer=layer_name,
        )
    return BackendFeedback(QT_TRANSLATE_NOOP("ChartWidget", "{field} in {layer}"),
                           field=field_name, layer=layer_name)


def _clean_chart_colors(colors):
    clean_colors = []
    if colors is None:
        return clean_colors, None
    for c in colors:
        if not isinstance(c, str):
            return None, f"colors must be hex strings, got {c!r}"
        cs = c.strip()
        if not (cs.startswith("#") and len(cs) in (4, 7)):
            return None, f"invalid color {c!r}: use '#rrggbb' or '#rgb'"
        clean_colors.append(cs)
    return clean_colors, None


def _calculate_chart_for_layer(
    layer,
    field_name,
    chart_type="bar",
    colors=None,
    label_field=None,
    value_field=None,
    aggregate=None,
    cancel=None,
    pump_events=False,
):
    start = time.perf_counter()
    if chart_type in _DATA_ONLY_CHARTS:
        return {"ok": False, "error": _DATA_ONLY_ERROR.format(chart_type)}
    if layer is None:
        return {"ok": False, "error": "No layer provided"}
    if not isinstance(layer, QgsVectorLayer):
        return {"ok": False, "error": "Layer is not a vector layer"}

    field_idx = layer.fields().indexFromName(field_name)
    if field_idx == -1:
        return {"ok": False, "error": f"Field {field_name!r} not found"}
    clean_colors, color_error = _clean_chart_colors(colors)
    if color_error:
        return {"ok": False, "error": color_error}
    agg, agg_error = _resolve_chart_aggregate(aggregate, value_field)
    if agg_error:
        return {"ok": False, "error": agg_error}

    label_idx = -1
    attr_names = [field_name]
    if label_field:
        label_idx = layer.fields().indexFromName(label_field)
        if label_idx != -1 and label_field != field_name:
            attr_names.append(label_field)
    value_idx = -1
    if value_field:
        value_idx = layer.fields().indexFromName(value_field)
        if value_idx == -1:
            return {"ok": False, "error": f"Field {value_field!r} not found"}
        if value_field not in attr_names:
            attr_names.append(value_field)

    req = QgsFeatureRequest().setFlags(_no_geometry_flag())
    req.setSubsetOfAttributes(attr_names, layer.fields())

    groups = {}
    display_labels = {}
    scanned = 0
    for i, feature in enumerate(layer.getFeatures(req)):
        if _cancel_requested(cancel):
            return {"ok": False, "error": "cancelled by user", "cancelled": True}
        if i >= DEFAULT_FEATURE_SCAN_LIMIT:
            break
        attrs = feature.attributes()
        val = attrs[field_idx] if field_idx < len(attrs) else None
        num = None
        if value_idx != -1:
            num = _coerce_number(attrs[value_idx] if value_idx < len(attrs) else None)
        if val not in groups:
            groups[val] = _new_chart_acc()
        _update_chart_acc(groups[val], num)
        if label_idx != -1 and val not in display_labels:
            display = attrs[label_idx] if label_idx < len(attrs) else None
            if not _is_blank_chart_label(display):
                display_labels[val] = display
        scanned = i + 1
        if i % EVENT_PUMP_INTERVAL == 0:
            if pump_events:
                QCoreApplication.processEvents()
            elif hasattr(cancel, "setProgress"):
                cancel.setProgress(min(99.0, (i / DEFAULT_FEATURE_SCAN_LIMIT) * 100.0))

    result = {
        "ok": True,
        "chart_type": chart_type,
        "title": _chart_title(field_name, layer.name(), value_field, agg),
        "data": _finalize_chart_data(groups, display_labels, agg),
        "field": field_name,
        "layer_name": layer.name(),
        "aggregate": agg,
        "scanned_features": scanned,
        "truncated": scanned >= DEFAULT_FEATURE_SCAN_LIMIT,
    }
    if value_field:
        result["value_field"] = value_field
    if label_idx != -1:
        result["label_field"] = label_field
    if clean_colors:
        result["colors"] = clean_colors
    log_event(
        "layer.chart.scan",
        layer=result["layer_name"],
        field=field_name,
        scanned_features=scanned,
        truncated=result["truncated"],
        elapsed_ms=int((time.perf_counter() - start) * 1000),
    )
    return result


def _calculate_statistics_for_layer(layer, field_name=None, cancel=None, pump_events=False):
    start = time.perf_counter()
    if layer is None:
        return {"ok": False, "error": "No layer provided"}
    if not isinstance(layer, QgsVectorLayer):
        return {"ok": False, "error": "Layer is not a vector layer"}

    stats = {
        "layer_name": layer.name(),
        "total_features": layer.featureCount(),
        "valid": layer.isValid(),
        "crs": layer.crs().authid() if layer.crs().isValid() else None,
        # int: on PyQt6 the enum would be stored in the session as "GeometryType.Polygon"
        "geometry_type": int(getattr(layer.geometryType(), "value", layer.geometryType())),
    }

    if not field_name:
        result = {"ok": True, "statistics": stats}
        log_event(
            "layer.statistics.scan",
            layer=stats["layer_name"],
            field=None,
            scanned_features=0,
            truncated=False,
            elapsed_ms=int((time.perf_counter() - start) * 1000),
        )
        return result

    field_idx = layer.fields().indexFromName(field_name)
    if field_idx == -1:
        return {"ok": False, "error": f"Field {field_name!r} not found"}

    req = QgsFeatureRequest().setFlags(_no_geometry_flag())
    req.setSubsetOfAttributes([field_name], layer.fields())

    scanned = 0
    distinct_values = set()
    null_count = 0
    numeric_count = 0
    numeric_min = None
    numeric_max = None
    numeric_sum = 0.0
    numeric_sum_sq = 0.0
    for i, feature in enumerate(layer.getFeatures(req)):
        if _cancel_requested(cancel):
            return {"ok": False, "error": "cancelled by user", "cancelled": True}
        if i >= DEFAULT_FEATURE_SCAN_LIMIT:
            break
        attrs = feature.attributes()
        val = attrs[field_idx] if field_idx < len(attrs) else None
        scanned = i + 1
        distinct_values.add(val)
        if val is None:
            null_count += 1
        else:
            try:
                num = float(val)
            except (TypeError, ValueError):
                num = None
            if num is not None:
                numeric_count += 1
                numeric_sum += num
                numeric_sum_sq += num * num
                numeric_min = num if numeric_min is None else min(numeric_min, num)
                numeric_max = num if numeric_max is None else max(numeric_max, num)
        if i % EVENT_PUMP_INTERVAL == 0:
            if pump_events:
                QCoreApplication.processEvents()
            elif hasattr(cancel, "setProgress"):
                cancel.setProgress(min(99.0, (i / DEFAULT_FEATURE_SCAN_LIMIT) * 100.0))

    stats["field"] = field_name
    stats["distinct_count"] = len(distinct_values)
    stats["null_count"] = null_count
    stats["scanned_features"] = scanned
    stats["truncated"] = scanned >= DEFAULT_FEATURE_SCAN_LIMIT

    if numeric_count:
        stats["min"] = numeric_min
        stats["max"] = numeric_max
        stats["mean"] = numeric_sum / numeric_count
        stats["sum"] = numeric_sum
        stats["count"] = numeric_count
        if numeric_count > 1:
            variance = (
                numeric_sum_sq - ((numeric_sum * numeric_sum) / numeric_count)
            ) / (numeric_count - 1)
            stats["stdev"] = max(variance, 0.0) ** 0.5
        else:
            stats["stdev"] = 0.0

    result = {"ok": True, "statistics": stats}
    log_event(
        "layer.statistics.scan",
        layer=stats["layer_name"],
        field=field_name,
        scanned_features=stats.get("scanned_features", 0),
        truncated=bool(stats.get("truncated")),
        elapsed_ms=int((time.perf_counter() - start) * 1000),
    )
    return result


class _EventPumpingWriter:
    """Wraps a writer (e.g. ``io.StringIO``) and pumps the Qt event loop
    periodically so the UI stays responsive during long-running
    ``run_pyqgis`` execution.
    """

    def __init__(self, writer, write_threshold=20, char_threshold=2000):
        self._writer = writer
        self._write_count = 0
        self._char_count = 0
        self._write_threshold = write_threshold
        self._char_threshold = char_threshold

    def write(self, s):
        result = self._writer.write(s)
        self._write_count += 1
        self._char_count += len(s)
        if (
            self._write_count >= self._write_threshold
            or self._char_count >= self._char_threshold
        ):
            self._write_count = 0
            self._char_count = 0
            QCoreApplication.processEvents()
        return result

    def getvalue(self):
        return self._writer.getvalue()


class QgisToolkit:
    """Capability surface exposed to the agent. Construct on the main thread."""

    # Bound by the agent loop / dock on construction.
    should_stop_fn = None  # type: callable | None  # threaded "stop requested?"

    def __init__(self, iface, config=None):
        self.iface = iface
        self.config = config
        # Bound GDAL/OGR remote-source access (WFS/remote vector/raster URIs
        # opened by add_layer, Processing algorithms, etc.) so a slow/dead
        # endpoint can't block the main thread indefinitely.
        os.environ.setdefault("GDAL_HTTP_TIMEOUT", "20")
        os.environ.setdefault("GDAL_HTTP_CONNECTTIMEOUT", "10")
        self._alg_cache = None  # caches full algorithm list
        self._cancel = _CancellationRegistry()
        self._ask_emitter = None
        self._ask_expired_listener = None
        self._ask_user_lock = threading.Lock()
        self._ask_user_pending = None
        self._bg_task_lock = threading.Lock()
        self._bg_tasks = set()
        self._analysis_cache = AnalysisCache()
        self._ns_template = None  # cached exec namespace
        # dirty flag — set when a tool may have mutated project state.
        self._canvas_dirty = False
        # Temp .qgz path of the last project snapshot taken before a
        # destructive run_pyqgis run; None when no snapshot is available.
        self._last_project_snapshot = None
        # Track GeoTIFF temp files from gee_add_layer export_format='geotiff'
        # for automatic cleanup on layer removal / plugin unload.
        self._gee_tiff_sources = {}  # layer_id -> file_path
        # Track GIF temp files from gee_animation for cleanup on plugin unload.
        self._gee_gif_sources = []   # list of file_path
        self._gee_tiff_cleanup_connected = False
        self._gee_manifest_path = os.path.join(
            tempfile.gettempdir(), "agenticgis_gee_manifest.json"
        )
        self._clean_orphan_gee_tiffs()
        # Logical-name -> layer_id map of agent-created analysis/result layers.
        # These are meant to persist; the agent reuses them instead of
        # recreating and never auto-deletes them.
        self._analysis_layers = {}
        # Track temp file paths for is_analysis layers so they can be cleaned
        # up when the layer is removed or a session is reset.
        self._temp_layer_files = {}  # layer_id -> file_path
        # Session-level approval for tool categories (e.g., "gee").
        # Reset when the user starts a new chat session.
        self._session_approved_tool_categories = set()
        self._session_approval_generation = 0
        # hook QGIS's plugins-changed signal so the algorithm list
        # reflects newly-enabled providers (GRASS, SAGA, custom plugins)
        # without a plugin restart.
        try:
            from qgis.core import QgsApplication
            QgsApplication.pluginsChanged.connect(self._invalidate_alg_cache)
        except Exception:  # nosec B110
            pass
        # Cached GEE availability flag (None = not yet checked).
        self._gee_available_cached = None
        # Structured workspace-state registry that survives history compaction.
        from ..core.agent_state import AgentState
        self._agent_state = AgentState()
        # Scan layers already loaded in the project so the agent state
        # summary is never stale at startup.
        self._scan_existing_layers()

    def _scan_existing_layers(self):
        """Register all existing project layers in the agent state.

        Called once on toolkit construction so the system prompt already
        reflects the current workspace even when the user opens the plugin
        dock after loading a project.
        """
        try:
            layers = list(QgsProject.instance().mapLayers().values())
        except Exception:  # nosec B110
            return
        for layer in layers:
            if not layer:
                continue
            try:
                self._agent_state.register_layer(
                    layer_id=layer.id(),
                    name=layer.name(),
                    layer_type=_map_layer_type_name(layer),
                    crs=layer.crs().authid() if layer.crs().isValid() else None,
                    feature_count=_safe_feature_count(layer) if isinstance(layer, QgsVectorLayer) else None,
                    fields=[f.name() for f in layer.fields()] if isinstance(layer, QgsVectorLayer) else None,
                    source=layer.publicSource(),
                    is_analysis=bool(layer.customProperty("agenticgis/analysis")),
                )
            except Exception:  # nosec B110
                pass

    def agent_state_summary(self):
        """Return a compact workspace summary suitable for injection into prompts."""
        try:
            return self._agent_state.to_system_prompt_section()
        except Exception:  # nosec B110
            return ""

    # ------------------------------------------------------------------ #
    # GEE availability (cheap, cached, main-thread-safe)                  #
    # ------------------------------------------------------------------ #
    def gee_available(self):
        """Return True if the ee_plugin is importable/installed in this QGIS session.

        The result is cached for the toolkit lifetime so subsequent calls are
        free.  On any unexpected error the method returns True (fail-open):
        wrongly including the GEE prompt costs a few tokens; wrongly excluding
        it would break GEE features for users who have the plugin installed.
        """
        if self._gee_available_cached is not None:
            return self._gee_available_cached
        result = True  # fail-open default
        try:
            import qgis.utils as _qutils
            if "ee_plugin" in (getattr(_qutils, "plugins", {}) or {}):
                result = True
            else:
                try:
                    import importlib.util as _ilu
                    result = _ilu.find_spec("ee_plugin") is not None
                except Exception:  # nosec B110
                    result = True
        except Exception:  # nosec B110
            result = True
        self._gee_available_cached = result
        return result

    # ------------------------------------------------------------------ #
    # Clarifying-question flow (ask_user tool)                            #
    # ------------------------------------------------------------------ #
    def set_ask_user_emitter(self, emitter):
        """Register a callback that asks the user a clarifying question.

        The emitter signature is ``emitter(question, options, allow_free_text, request)``.
        It is expected to be non-blocking; it fires ``self._resolve_ask_user(payload)``
        from the main thread when the user replies (or the dock is cleared).
        """
        self._ask_emitter = emitter

    def set_ask_user_expired_listener(self, listener):
        """Register ``listener(request)``, called when a prompt times out unanswered.

        It runs on the worker thread that was waiting, so a UI listener must
        marshal to the main thread (e.g. a queued signal). ``request`` is the
        same object the emitter received; ``is_pending_ask_user(request)`` is
        already False when the listener runs.
        """
        self._ask_expired_listener = listener

    def ask_user(self, question, options, allow_free_text=True):
        """Toolkit implementation of the ``ask_user`` tool.

        Return contract (deliberately different from the other toolkit
        methods, which wrap returns in ``{"ok": ...}``):

        - Success: a raw dict ``{"choice": str|None, "free_text": str|None, "cancelled": bool}``.
        - Validation failure (bad options / question, or recursive call): a
          plain string starting with ``"ask_user: "`` describing the error.
          The backends do not set ``is_error`` on these — schema validation
          is a separate concern from operation outcome.
        """
        return self._ask_user(question, options, allow_free_text)

    def _ask_user(self, question, options, allow_free_text, *, display_question=None):
        """Show a prompt. Only first-party callers supply prepared options."""
        if not isinstance(question, str) or not question.strip():
            log_event("ask_user.validation_error", reason="empty_question")
            return "ask_user: question must be a non-empty string"

        if display_question is None:
            options = self._normalize_ask_user_options(options)
            display_question = question
        if len(options) < 2:
            log_event(
                "ask_user.validation_error",
                reason="not_enough_options",
                option_count=len(options),
            )
            return f"ask_user: options must have 2-4 items, got {len(options)}"
        dropped = max(0, len(options) - 4)
        options = options[:4]

        if self._ask_emitter is None:
            return {"choice": None, "free_text": None, "cancelled": True}

        # Recursive guard: only one ask_user at a time
        with self._ask_user_lock:
            if self._ask_user_pending is not None:
                return "ask_user: already waiting for user input"

            wait = threading.Event()
            self._ask_user_pending = (wait, {"choice": None, "free_text": None, "cancelled": False})

        try:
            if self._ask_emitter is not None:
                self._ask_emitter(display_question, list(options), bool(allow_free_text), wait)

            # Wait for the dock (or a test) to fire _resolve_ask_user.
            # Bound the wait so a forgotten card doesn't wedge the worker
            # forever; default 10 minutes, configurable via the toolkit config.
            ask_timeout = 600.0
            if self.config is not None:
                ask_timeout = self.config.get("ask_user_timeout", ask_timeout)
            wait_evt, slot = self._ask_user_pending
            if not wait_evt.wait(timeout=ask_timeout):
                # Timed out waiting for the user — resolve as cancelled so
                # the slot shape matches _resolve_ask_user({cancelled: True}).
                log_event(
                    "ask_user.timeout",
                    question=question[:200],
                    timeout_s=ask_timeout,
                )
                with self._ask_user_lock:
                    # An answer can land between wait() timing out and taking the lock; keep it.
                    expired = self._ask_user_pending is not None and not wait_evt.is_set()
                    if expired:
                        slot["choice"] = None
                        slot["free_text"] = None
                        slot["cancelled"] = True
                        wait_evt.set()
                listener = self._ask_expired_listener
                if expired and listener is not None:
                    try:
                        listener(wait_evt)
                    except Exception as exc:
                        log_event("ask_user.expired_listener_error", error=str(exc))
        finally:
            with self._ask_user_lock:
                payload = (
                    self._ask_user_pending[1]
                    if self._ask_user_pending is not None
                    else {"choice": None, "free_text": None, "cancelled": True}
                )
                self._ask_user_pending = None
        if dropped and not payload.get("cancelled"):
            # The card shows at most four options; tell the model the rest were never offered.
            payload = dict(payload, note=f"Only the first 4 options were shown to the user; {dropped} were dropped.")
        return payload

    @staticmethod
    def _normalize_ask_user_options(options):
        """Accept common model-emitted option shapes and return label dicts."""
        normalized = []
        if isinstance(options, dict):
            options = [
                {"label": str(key), "description": str(value) if value is not None else ""}
                for key, value in options.items()
            ]
        if not isinstance(options, (list, tuple)):
            return normalized

        for item in options:
            if isinstance(item, str):
                label = item.strip()
                desc = ""
            elif isinstance(item, dict):
                raw_label = None
                for _k in ("label", "title", "name", "value", "choice"):
                    raw_label = item.get(_k)
                    if raw_label:
                        break
                label = str(raw_label).strip() if raw_label is not None else ""
                raw_desc = item.get("description") or item.get("detail") or item.get("help") or ""
                desc = str(raw_desc).strip() if raw_desc is not None else ""
            else:
                label = str(item).strip() if item is not None else ""
                desc = ""
            if not label:
                continue
            normalized.append({"label": label, "description": desc})

        if len(normalized) == 1:
            normalized.append({
                "label": "Cancel",
                "description": "Stop this question and do not continue with that operation.",
                "display_label": QCoreApplication.translate("AskUserCard", "Cancel"),
                "display_description": QCoreApplication.translate(
                    "AskUserCard", "Stop this question and do not continue with that operation."
                ),
            })
        return normalized

    def is_pending_ask_user(self, request):
        """True while ``request`` is the prompt being waited on (not answered, cancelled or timed out)."""
        with self._ask_user_lock:
            pending = self._ask_user_pending
            return pending is not None and pending[0] is request and not request.is_set()

    def cancel_pending_ask_user(self):
        self._resolve_ask_user({"cancelled": True})

    def _resolve_ask_user(self, payload, *, request=None):
        """Resolve the matching toolkit prompt, or cancel the current slot."""
        with self._ask_user_lock:
            pending = self._ask_user_pending
            if pending is None:
                return
            wait_evt, slot = pending
            if wait_evt.is_set() or (request is not None and request is not wait_evt):
                return
            slot["choice"] = payload.get("choice")
            slot["free_text"] = payload.get("free_text")
            slot["cancelled"] = bool(payload.get("cancelled", False))
            wait_evt.set()

    # ------------------------------------------------------------------ #
    # External access guardrails                                         #
    # ------------------------------------------------------------------ #
    _PATH_RE = re.compile(r"(^/|^~[/\\]|^\.[/\\]|^\.\.[/\\]|^[A-Za-z]:[/\\])")
    _FILE_SUFFIX_RE = re.compile(
        r"\.(shp|gpkg|geojson|json|csv|tsv|xlsx?|kml|kmz|tif|tiff|vrt|qgz|qgs|sqlite|db)(?:$|[?#])",
        re.IGNORECASE,
    )
    _EXTERNAL_CODE_MARKERS = (
        "open(",
        "Path(",
        "pathlib",
        "os.listdir(",
        "os.scandir(",
        "os.walk(",
        "glob.glob(",
        "QgsProject.instance().read(",
        "urllib",
        "requests",
        "socket.",
        "pandas.read_",
        "geopandas.read_",
    )
    _STRING_LITERAL_RE = re.compile(
        r"""(?P<quote>['"])(?P<value>(?:\\.|(?!\1).)*)(?P=quote)""",
        re.DOTALL,
    )

    def _known_layer_ids(self):
        try:
            return set(QgsProject.instance().mapLayers().keys())
        except Exception:
            return set()

    def _looks_external_reference(self, value):
        if not isinstance(value, str):
            return False
        text = value.strip()
        if not text:
            return False
        if text in self._known_layer_ids():
            return False
        lowered = text.lower()
        if lowered in ("memory:", "temporary_output", "temp", "scratch"):
            return False
        if lowered.startswith(("memory:", "scratch:", "qgis:")):
            return False
        if "://" in lowered:
            return True
        if self._PATH_RE.search(text):
            return True
        return bool(self._FILE_SUFFIX_RE.search(text))

    def _iter_strings(self, value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from self._iter_strings(item)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                yield from self._iter_strings(item)

    @staticmethod
    def _tool_category(tool_name):
        """Return a category string for session-level approval grouping.

        Tools in the same category share a single session approval prompt.
        Returns None for tools that are not part of a grouped category.
        """
        if tool_name.startswith("gee_"):
            return "gee"
        return None

    @staticmethod
    def _external_detail_lines(lines):
        """Cap the per-target lines shown under a permission question."""
        if len(lines) <= 6:
            return lines
        more = QCoreApplication.translate("ExternalAccess", "…and {count} more").format(count=len(lines) - 5)
        return lines[:5] + [more]

    def _external_access_reasons(self, tool_name, args):
        """Return (diagnostic reason, displayed reason, displayed detail lines) for one operation.

        The detail lines name every target the approval covers, one per line;
        the card shows them under the question.
        """
        args = dict(args or {})
        if tool_name == "add_layer" and self._looks_external_reference(args.get("uri")):
            uri = args["uri"]
            return f"load external layer source: {uri}", QCoreApplication.translate(
                "ExternalAccess", "load a layer from a file or web address that is not in this project"
            ), [str(uri)]

        if tool_name == "run_processing":
            params = args.get("params") or {}
            items = params.items() if isinstance(params, dict) else [("", params)]
            targets = {}  # path -> written to (an OUTPUT parameter), in first-seen order
            for key, value in items:
                is_output = "OUTPUT" in str(key).upper()
                for text in self._iter_strings(value):
                    if self._looks_external_reference(text):
                        targets[text] = targets.get(text, False) or is_output
            if targets:
                read_line = QCoreApplication.translate("ExternalAccess", "Read: {path}")
                write_line = QCoreApplication.translate("ExternalAccess", "Write: {path}")
                return (
                    "use external processing path or URI: " + ", ".join(
                        f"{path} (write)" if written else path for path, written in targets.items()
                    ),
                    QCoreApplication.translate(
                        "ExternalAccess", "use files or web addresses that are not layers in this project"
                    ),
                    self._external_detail_lines([
                        (write_line if written else read_line).format(path=path)
                        for path, written in targets.items()
                    ]),
                )

        if tool_name == "run_pyqgis":
            code = args.get("code") or ""
            # External access for run_pyqgis is granted ONLY by the user (via
            # the confirm_external_access popup or the
            # external_access_always_allowed config). Agent-authored code can
            # no longer self-grant access by writing ALLOW_EXTERNAL_ACCESS=True.
            values = list(dict.fromkeys(
                match.group("value") for match in self._STRING_LITERAL_RE.finditer(code)
                if self._looks_external_reference(match.group("value"))
            ))
            if values:
                return (
                    "run PyQGIS code that references external path or URI: " + ", ".join(values),
                    QCoreApplication.translate(
                        "ExternalAccess",
                        "run code that uses files or web addresses that are not layers in this project"
                    ),
                    self._external_detail_lines(values),
                )
            for marker in self._EXTERNAL_CODE_MARKERS:
                if marker in code:
                    return (
                        f"run PyQGIS code that may access files, URLs, or sources outside loaded layers ({marker})",
                        QCoreApplication.translate(
                            "ExternalAccess",
                            "run code that may read or write files or web addresses"
                            " that are not layers in this project"
                        ),
                        [],
                    )

        if tool_name == "web_fetch":
            url = args.get("url") or ""
            if isinstance(url, str) and url.lower().startswith(("http://", "https://")):
                return f"fetch external URL: {url}", QCoreApplication.translate(
                    "ExternalAccess", "fetch external URL: {url}"
                ).format(url=url), []

        if tool_name == "gee_dataset_info":
            ds = args.get("dataset_id") or ""
            if isinstance(ds, str) and ds.strip():
                dataset = ds.strip()
                return (
                    f"fetch Earth Engine dataset metadata from the public STAC catalog for '{dataset}'",
                    QCoreApplication.translate(
                        "ExternalAccess", "look up the Earth Engine dataset '{dataset}' in Google's public catalog"
                    ).format(dataset=dataset),
                    [],
                )

        if tool_name in ("gee_add_layer", "gee_animation"):
            # Name what will run: the layer name and the start of the expression (it holds the dataset id).
            details = [str(args["name"])] if args.get("name") else []
            code = " ".join(str(args.get("code") or "").split())
            if code:
                details.append(code if len(code) <= 200 else code[:200] + "…")
            if tool_name == "gee_add_layer":
                return (
                    "run an Earth Engine expression and add the result to the canvas",
                    QCoreApplication.translate(
                        "ExternalAccess", "run an Earth Engine expression and add the result to the canvas"
                    ),
                    details,
                )
            return (
                "run an Earth Engine expression and build an animated GIF timelapse",
                QCoreApplication.translate(
                    "ExternalAccess", "run an Earth Engine expression and build an animated GIF timelapse"
                ),
                details,
            )

        return None

    def confirm_external_access(self, tool_name, args):
        """Return None when allowed, otherwise a tool-style error result.

        External file/path/URL access is allowed only after the user confirms
        through one controlled permission popup. Returning ``None`` means
        allowed; returning a dict blocks the original tool call.
        """
        reasons = self._external_access_reasons(tool_name, args)
        if reasons is None:
            return None
        reason, display_reason, details = reasons
        # Model-supplied values must not add lines: the card reads line 1 as the question, the rest as targets.
        display_reason = " ".join(str(display_reason).split())
        details = [" ".join(str(d).split()) for d in details]
        if self.config and self.config.get("external_access_always_allowed", False):
            log_event("external_access.allowed", tool=tool_name, reason=reason, permanent=True)
            return None

        category = self._tool_category(tool_name)
        with self._ask_user_lock:
            approval_generation = self._session_approval_generation
            approved = category in self._session_approved_tool_categories
        if approved:
            log_event("external_access.allowed", tool=tool_name, reason=reason, session_category=category)
            return None

        options = [
            {
                "label": "Allow once",
                "role": "allow",
                "display_label": QCoreApplication.translate("ExternalAccess", "Allow once"),
                "description": QCoreApplication.translate(
                    "ExternalAccess", "Permit this operation, then ask again next time."
                ),
            },
            {
                "label": "Always allow",
                "role": "allow",
                "display_label": QCoreApplication.translate("ExternalAccess", "Always allow"),
                "description": QCoreApplication.translate(
                    "ExternalAccess",
                    "Stop asking: allow every file, web address, code and Earth Engine request,"
                    " in all chats, until you turn this off in Settings."
                ),
            },
            {
                "label": "Deny",
                "role": "deny",
                "display_label": QCoreApplication.translate("ExternalAccess", "Deny"),
                "description": QCoreApplication.translate(
                    "ExternalAccess", "Block this operation and keep analysis inside loaded layers."
                ),
            },
        ]
        if category == "gee":
            # Insert session-level approval for GEE tools before "Always allow"
            options.insert(1, {
                "label": "Allow all GEE tools for this session",
                "role": "allow",
                "display_label": QCoreApplication.translate("ExternalAccess", "Allow all GEE tools for this session"),
                "description": QCoreApplication.translate(
                    "ExternalAccess", "Permit all Earth Engine operations during this chat session."
                ),
            })

        # The card shows the first line as the question and the rest as the list of targets.
        display_question = "\n".join([
            QCoreApplication.translate("ExternalAccess", "Allow AgenticGIS to {reason}?").format(reason=display_reason),
            *details,
        ])
        answer = self._ask_user(
            f"Allow AgenticGIS to {reason}?",
            options,
            allow_free_text=False,
            display_question=display_question,
        )
        if isinstance(answer, str):
            log_event("external_access.permission_error", tool=tool_name, error=answer)
            return {"ok": False, "error": answer, "cancelled": True}
        choice = None if answer.get("cancelled") else answer.get("choice")
        if choice == "Allow once":
            log_event("external_access.allowed", tool=tool_name, reason=reason)
            return None
        if choice == "Allow all GEE tools for this session" and category == "gee":
            with self._ask_user_lock:
                granted = approval_generation == self._session_approval_generation
                if granted:
                    self._session_approved_tool_categories.add(category)
            if granted:
                log_event("external_access.allowed", tool=tool_name, reason=reason, session_category=category)
                return None
        if choice == "Always allow":
            if self.config:
                self.config.set("external_access_always_allowed", True)
            log_event("external_access.allowed", tool=tool_name, reason=reason, permanent=True)
            return None
        log_event("external_access.denied", tool=tool_name, reason=reason, choice=choice)
        return {
            "ok": False,
            "error": f"Permission denied: {reason}",
            "cancelled": True,
        }

    def clear_session_approvals(self):
        """Reset session-level tool-category approvals (e.g., when starting a new chat session)."""
        with self._ask_user_lock:
            self._session_approval_generation += 1
            self._session_approved_tool_categories.clear()

    def reset_agent_state(self):
        """Reset the agent's workspace-state registry for a new chat session.

        Clears all session-specific accumulators (layers, processing history,
        analysis results, errors), deletes temp files for is_analysis layers,
        and rescans the current project so the new session starts with an
        accurate view of the workspace.
        """
        if self._agent_state is not None:
            self._agent_state.reset()
        self._delete_temp_analysis_layer_files()
        self._scan_existing_layers()

    def _delete_temp_analysis_layer_files(self):
        """Delete source files for tracked is_analysis temp layers."""
        for path in list(self._temp_layer_files.values()):
            try:
                os.unlink(path)
            except Exception:  # nosec B110
                pass
        self._temp_layer_files.clear()

    # ------------------------------------------------------------------ #
    # Cancellation helpers                                                #
    # ------------------------------------------------------------------ #
    def request_cancel(self):
        """Called by the dock's Stop button. Flips the active token and
        directly cancels any pending QgsTask background workers."""
        self._cancel.cancel()
        self._cancel_all_bg_tasks()
        log_event("toolkit.cancel.requested")

    def _cancel_all_bg_tasks(self):
        """Cancel any remaining QgsTask workers immediately."""
        self._ensure_background_task_state()
        with self._bg_task_lock:
            for task in list(self._bg_tasks):
                try:
                    task.cancel()
                except Exception:  # nosec B110
                    pass

    def is_cancelled(self):
        return self._cancel.is_cancelled()

    # ------------------------------------------------------------------ #
    # Background-safe tools (heavy I/O or compute off the main thread)    #
    # ------------------------------------------------------------------ #
    _BACKGROUND_TOOLS = {
        "analyze_layer",
        "create_chart",
        "get_layer_statistics",
        "web_fetch",
        "gee_status",
        "gee_dataset_info",
        "gee_add_layer",
        "gee_animation",
    }

    def _ensure_background_task_state(self):
        """Initialize background-task fields for live dev-reloaded instances."""
        if not hasattr(self, "_bg_task_lock"):
            self._bg_task_lock = threading.Lock()
        if not hasattr(self, "_bg_tasks"):
            self._bg_tasks = set()

    def _ensure_analysis_cache(self):
        if not hasattr(self, "_analysis_cache"):
            self._analysis_cache = AnalysisCache()
        return self._analysis_cache

    def _analysis_cache_key(self, layer, args):
        fields = args.get("fields")
        if fields is None and args.get("field_name"):
            fields = [args.get("field_name")]
        fields_key = tuple(fields or ())
        return (
            layer_cache_token(layer),
            args.get("analysis_type", "auto"),
            fields_key,
            int(args.get("sample_limit", 5) or 0),
            int(args.get("scan_limit", DEFAULT_FEATURE_SCAN_LIMIT) or 0),
            int(args.get("top_limit", 10) or 0),
        )

    def can_run_background(self, name):
        return name in self._BACKGROUND_TOOLS

    def run_background_tool(self, executor, name, args):
        """Run supported read-only layer analysis using QgsTask.

        The live project layer is inspected on the main thread, then the
        background task opens its own read-only QgsVectorLayer from the same
        source URI. Memory/scratch layers fall back to the main-thread path
        because they cannot be safely reopened in a task.
        """
        args = dict(args or {})
        layer_id = args.get("layer_id")
        start = time.perf_counter()
        self._ensure_background_task_state()
        log_event("background_tool.start", tool=name, layer_id=layer_id)

        # Inline-data charts never touch QGIS — no task or layer needed.
        if name == "create_chart" and args.get("data") is not None:
            result = self.create_chart(**args)
            log_event(
                "background_tool.end",
                tool=name,
                path="inline_data",
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                ok=bool(result.get("ok")) if isinstance(result, dict) else None,
            )
            return result

        # ------------------------------------------------------------------
        # GEE tools — run heavy network / compute off the main thread.
        # ------------------------------------------------------------------
        if name == "gee_status":
            def _gee_status_worker(_task):
                return self.gee_status()

            result = self._run_qgs_task(executor, "GEE status", _gee_status_worker)
            log_event(
                "background_tool.end",
                tool=name,
                path="qgs_task",
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                ok=bool(result.get("ok")) if isinstance(result, dict) else None,
            )
            return result

        if name == "gee_dataset_info":
            ds_id = args.get("dataset_id", "")

            def _gee_info_worker(_task):
                return self.gee_dataset_info(dataset_id=ds_id)

            result = self._run_qgs_task(
                executor, f"GEE info {ds_id}", _gee_info_worker
            )
            log_event(
                "background_tool.end",
                tool=name,
                path="qgs_task",
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                ok=bool(result.get("ok")) if isinstance(result, dict) else None,
            )
            return result

        if name == "web_fetch":
            url = args.get("url", "")

            def _web_fetch_worker(_task):
                return self.web_fetch(
                    url=url,
                    max_length=args.get("max_length", 500000),
                    verify_ssl=args.get("verify_ssl", True),
                    task=_task,
                )

            result = self._run_qgs_task(
                executor, f"Fetch: {url[:50]}", _web_fetch_worker
            )
            log_event(
                "background_tool.end",
                tool=name,
                path="qgs_task",
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                ok=bool(result.get("ok")) if isinstance(result, dict) else None,
            )
            return result

        if name == "gee_add_layer":
            # Phase 1 — main-thread setup (region, mode selection).
            setup = executor.run_sync(
                lambda: self._gee_add_layer_setup(**args),
                timeout=_BG_TASK_FALLBACK_TIMEOUT,
            )
            if isinstance(setup, dict) and not setup.get("ok"):
                log_event(
                    "background_tool.end",
                    tool=name,
                    path="setup_error",
                    elapsed_ms=int((time.perf_counter() - start) * 1000),
                    ok=False,
                )
                return setup
            if isinstance(setup, dict) and setup.get("needs_decision"):
                log_event(
                    "background_tool.end",
                    tool=name,
                    path="needs_decision",
                    elapsed_ms=int((time.perf_counter() - start) * 1000),
                    ok=True,
                )
                return setup

            # Phase 2 — background task (EE execution + download).
            def _gee_layer_worker(_task):
                task = self._GeeAddLayerTask(
                    f"GEE: {setup['name']}",
                    setup["code"],
                    setup["vis_params"],
                    setup["name"],
                    setup.get("region"),
                    setup.get("features"),
                    setup["export_format"],
                    setup["export_scale"],
                )
                QgsApplication.taskManager().addTask(task)
                if not task.waitForFinished(180000):  # 3 min
                    task.cancel()
                    _cleanup_gee_download(task.download_path)
                    return {"ok": False, "error": "GEE task timed out after 3 minutes"}
                if task.error_msg:
                    _cleanup_gee_download(task.download_path)
                    return {"ok": False, "error": task.error_msg}
                return {
                    "ok": True,
                    "download_path": task.download_path,
                    "result_data": task.result_data,
                    "final_scale": task.final_scale,
                    "export_format": setup["export_format"],
                    "name": setup["name"],
                    "region_layer": setup.get("region_layer"),
                    "zoom": setup.get("zoom", True),
                    "mode_used": setup.get("mode_used"),
                }

            worker_result = self._run_qgs_task(
                executor, f"GEE: {setup['name']}", _gee_layer_worker
            )
            if isinstance(worker_result, dict) and not worker_result.get("ok"):
                log_event(
                    "background_tool.end",
                    tool=name,
                    path="worker_error",
                    elapsed_ms=int((time.perf_counter() - start) * 1000),
                    ok=False,
                )
                return worker_result

            # Phase 3 — main-thread finalisation (create layer, add to project).
            result = executor.run_sync(
                lambda: self._gee_add_layer_finish(worker_result),
                timeout=_BG_TASK_FALLBACK_TIMEOUT,
            )
            log_event(
                "background_tool.end",
                tool=name,
                path="qgs_task",
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                ok=bool(result.get("ok")) if isinstance(result, dict) else None,
            )
            return result

        if name == "gee_animation":
            # Phase 1 — main-thread setup (region build, validation).
            setup = executor.run_sync(
                lambda: self._gee_animation_setup(**args),
                timeout=_BG_TASK_FALLBACK_TIMEOUT,
            )
            if isinstance(setup, dict) and not setup.get("ok"):
                log_event(
                    "background_tool.end",
                    tool=name,
                    path="setup_error",
                    elapsed_ms=int((time.perf_counter() - start) * 1000),
                    ok=False,
                )
                return setup
            if isinstance(setup, dict) and setup.get("needs_decision"):
                log_event(
                    "background_tool.end",
                    tool=name,
                    path="needs_decision",
                    elapsed_ms=int((time.perf_counter() - start) * 1000),
                    ok=True,
                )
                return setup

            # Phase 2 — background task (EE execution + GIF download).
            def _gee_animation_worker(_task):
                task = self._GeeAnimationTask(
                    f"GEE animation: {setup['name']}",
                    setup["code"],
                    setup["vis_params"],
                    setup["name"],
                    setup.get("region"),
                    setup.get("features"),
                    setup["fps"],
                    setup["dimensions"],
                    setup.get("frame_labels"),
                )
                QgsApplication.taskManager().addTask(task)
                if not task.waitForFinished(180000):  # 3 min
                    task.cancel()
                    _cleanup_gee_download(task.gif_path)
                    return {"ok": False, "error": "GEE animation task timed out after 3 minutes"}
                if task.error_msg or not task.gif_path:
                    _cleanup_gee_download(task.gif_path)
                    return {
                        "ok": False,
                        "error": task.error_msg or "GIF generation failed (no output produced)",
                    }
                return {
                    "ok": True,
                    "gif_path": task.gif_path,
                    "name": setup["name"],
                    "fps": setup["fps"],
                    "dimensions": setup["dimensions"],
                    "frame_labels": setup.get("frame_labels"),
                    "labels_burned": task.labels_burned,
                }

            worker_result = self._run_qgs_task(
                executor, f"GEE animation: {setup['name']}", _gee_animation_worker
            )
            if isinstance(worker_result, dict) and not worker_result.get("ok"):
                log_event(
                    "background_tool.end",
                    tool=name,
                    path="worker_error",
                    elapsed_ms=int((time.perf_counter() - start) * 1000),
                    ok=False,
                    error=str(worker_result.get("error"))[:500],
                )
                return worker_result

            # Phase 3 — main-thread finalisation (register temp file).
            result = executor.run_sync(
                lambda: self._gee_animation_finish(worker_result),
                timeout=_BG_TASK_FALLBACK_TIMEOUT,
            )
            log_event(
                "background_tool.end",
                tool=name,
                path="qgs_task",
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                ok=bool(result.get("ok")) if isinstance(result, dict) else None,
            )
            return result

        # ------------------------------------------------------------------
        # Vector-layer analysis tools (original background path).
        # ------------------------------------------------------------------
        def snapshot():
            layer = QgsProject.instance().mapLayer(layer_id)
            if layer is None:
                return {"error": {"ok": False, "error": f"No layer with id {layer_id!r}"}}
            if not isinstance(layer, QgsVectorLayer):
                return {"error": {"ok": False, "error": "Layer is not a vector layer"}}
            provider = layer.providerType()
            source = layer.source()
            if not source or provider == "memory":
                return {"fallback": True}
            return {
                "source": source,
                "provider": provider,
                "name": layer.name(),
                "cache_key": self._analysis_cache_key(layer, args)
                if name == "analyze_layer" else None,
            }

        snap = executor.run_sync(snapshot)
        if snap.get("error") is not None:
            log_event(
                "background_tool.end",
                tool=name,
                path="snapshot_error",
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                ok=False,
            )
            return snap["error"]
        if snap.get("fallback"):
            result = executor.run_sync(lambda: getattr(self, name)(**args), timeout=_BG_TASK_FALLBACK_TIMEOUT)
            log_event(
                "background_tool.end",
                tool=name,
                path="fallback_main_thread",
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                ok=bool(result.get("ok")) if isinstance(result, dict) else None,
            )
            return result

        def worker(task):
            layer = QgsVectorLayer(snap["source"], snap["name"], snap["provider"])
            if not layer.isValid():
                return executor.run_sync(lambda: getattr(self, name)(**args), timeout=_BG_TASK_FALLBACK_TIMEOUT)
            if name == "analyze_layer":
                cache = self._ensure_analysis_cache()
                cached = cache.get(snap["cache_key"])
                if cached is not None:
                    cached["cached"] = True
                    return cached
                result = self._analyze_layer_object(layer, args, feedback=task)
                if isinstance(result, dict) and result.get("ok"):
                    cache.set(snap["cache_key"], result)
                return result
            if name == "create_chart":
                return _calculate_chart_for_layer(
                    layer,
                    args.get("field_name"),
                    args.get("chart_type", "bar"),
                    colors=args.get("colors"),
                    label_field=args.get("label_field"),
                    value_field=args.get("value_field"),
                    aggregate=args.get("aggregate"),
                    cancel=task,
                    pump_events=False,
                )
            return _calculate_statistics_for_layer(
                layer,
                args.get("field_name"),
                cancel=task,
                pump_events=False,
            )

        result = self._run_qgs_task(executor, f"AgenticGIS {name}", worker)
        log_event(
            "background_tool.end",
            tool=name,
            path="qgs_task",
            elapsed_ms=int((time.perf_counter() - start) * 1000),
            ok=bool(result.get("ok")) if isinstance(result, dict) else None,
            cancelled=bool(result.get("cancelled")) if isinstance(result, dict) else False,
        )
        return result

    def _run_qgs_task(self, executor, description, worker):
        self._ensure_background_task_state()
        slot = {"done": threading.Event(), "result": None, "error": None, "task": None}

        def finished(exception, value=None):
            slot["error"] = exception
            slot["result"] = value
            slot["done"].set()

        def start_task():
            task = QgsTask.fromFunction(description, worker, on_finished=finished)
            slot["task"] = task
            with self._bg_task_lock:
                self._bg_tasks.add(task)
            QgsApplication.taskManager().addTask(task)
            log_event("qgs_task.added", description=description)
            return task

        task = executor.run_sync(start_task)
        start = time.perf_counter()
        cancel_sent = False
        cancel_time = None  # monotonic timestamp when cancel was sent
        try:
            while not slot["done"].wait(0.05):
                if cancel_sent:
                    # Already cancelled — give the task a hard 30s window to
                    # wind down, then abandon it so the worker thread isn't
                    # wedged forever by a task that ignores cancel().
                    if cancel_time is not None and time.monotonic() - cancel_time > 30.0:
                        log_event(
                            "qgs_task.cancel.timeout",
                            description=description,
                            elapsed_ms=int((time.perf_counter() - start) * 1000),
                            grace_s=30.0,
                        )
                        break
                    continue

                if not self.is_cancelled():
                    continue

                cancel_sent = True
                cancel_time = time.monotonic()

                def cancel_task():
                    try:
                        task.cancel()
                    finally:
                        log_event(
                            "qgs_task.cancel",
                            description=description,
                            elapsed_ms=int((time.perf_counter() - start) * 1000),
                        )

                try:
                    executor.run_sync(cancel_task)
                except Exception as exc:
                    log_event(
                        "qgs_task.cancel.error",
                        description=description,
                        elapsed_ms=int((time.perf_counter() - start) * 1000),
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
            if not slot["done"].is_set():
                # Broke out of the wait loop after the post-cancel grace
                # period — the task ignored cancel() and is orphaned.
                # Treat it as a cancellation so the worker is released.
                return {
                    "ok": False,
                    "error": "cancelled by user (task did not stop within 30s)",
                    "cancelled": True,
                }
            if slot["error"] is not None:
                log_event(
                    "qgs_task.error",
                    description=description,
                    elapsed_ms=int((time.perf_counter() - start) * 1000),
                    error_type=type(slot["error"]).__name__,
                )
                return {
                    "ok": False,
                    "error": f"{type(slot['error']).__name__}: {slot['error']}",
                }
            log_event(
                "qgs_task.done",
                description=description,
                elapsed_ms=int((time.perf_counter() - start) * 1000),
            )
            return slot["result"]
        finally:
            with self._bg_task_lock:
                self._bg_tasks.discard(task)

    # list of (module_path, attribute) tuples we treat as destructive.
    # Code that imports any of these is refused when the safety flag is on.
    _DANGEROUS_SYMBOLS = (
        ("os", "system"),
        ("os", "remove"),
        ("os", "unlink"),
        ("os", "rmdir"),
        ("shutil", "rmtree"),
        ("subprocess", "Popen"),
        ("subprocess", "call"),
        ("subprocess", "run"),
        ("subprocess", "check_output"),
        ("ctypes", "CDLL"),
        ("ctypes", "WinDLL"),
    )

    def _dangerous_calls_blocked(self, code, ns):
        """Return True when the safety flag is on and the code uses a
        destructive builtin *and* does not set ``ALLOW_DANGEROUS = True``.

        We do a cheap string-level check rather than static analysis — the
        goal is to catch the obvious cases ("the agent tried to run rm"),
        not to be a sandbox. Anything that bypasses the string check is
        still subject to the user's existing OS-level permissions.
        """
        if not (self.config and self.config.get("confirm_dangerous_calls")):
            return False
        if "ALLOW_DANGEROUS = True" in code or "ALLOW_DANGEROUS=True" in code:
            return False
        lowered = code  # keep case — the dangerous names are lower-case already
        for mod, attr in self._DANGEROUS_SYMBOLS:
            # Look for ``mod.attr(`` or ``mod . attr(`` — the form that
            # actually invokes the function.
            needle = f"{mod}.{attr}("
            if needle in lowered:
                return True
        return False

    # ------------------------------------------------------------------ #
    # The catch-all: arbitrary PyQGIS execution                          #
    # ------------------------------------------------------------------ #
    def run_pyqgis(self, code, background=False):
        """Execute arbitrary PyQGIS ``code`` and return captured output.

        The execution namespace pre-binds the names a PyQGIS user expects:
        ``iface``, ``QgsProject``, ``qgis`` (core/gui), ``processing`` and the
        ``QgsApplication``. Assign to a variable named ``result`` to return a
        structured value to the agent. ``stdout``/``stderr`` are captured.

        A ``_cancel_check()`` callable is also injected; user code that calls
        it periodically can be interrupted by the Stop button. ``time.sleep``
        is wrapped to honour the same flag so a sleeping agent loop yields
        within a few hundred milliseconds.

        ``background`` is a routing hint consumed by ``core.tools.dispatch``:
        when true the call is run off the main thread (see
        ``run_pyqgis_background``). It is accepted here so a direct call that
        carries the key does not error — the threading decision belongs to the
        dispatcher, so this method always runs on whatever thread it is called.
        """
        start = time.perf_counter()
        log_event(
            "toolkit.run_pyqgis.start",
            code_len=len(code) if isinstance(code, str) else None,
            background=bool(background),
        )
        with self._cancel.scope() as (event, owner):
            result = self._run_pyqgis_inner(code, event, owner)
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            log_event(
                "toolkit.run_pyqgis.end",
                elapsed_ms=elapsed_ms,
                ok=bool(result.get("ok")) if isinstance(result, dict) else None,
                cancelled=bool(result.get("cancelled")) if isinstance(result, dict) else False,
            )
            if elapsed_ms > 5000 and isinstance(result, dict):
                result["slow_ms"] = elapsed_ms
                result.setdefault("hint", (
                    f"This call took {elapsed_ms // 1000}s on the QGIS main thread. "
                    "For field stats use get_layer_statistics; for summaries use "
                    "analyze_layer. For long downloads/network loops/heavy compute "
                    "that do not touch the QGIS UI, call run_pyqgis with "
                    "background=true so the UI stays responsive."
                ))
            return result

    def run_pyqgis_background(self, executor, code):
        """Run ``run_pyqgis`` code off the QGIS main thread via a ``QgsTask``.

        For network / IO / compute-heavy code (e.g. downloading many layers
        from an ArcGIS REST service) that does **not** touch the QGIS UI,
        canvas, or project. Those objects are not thread-safe and must stay on
        the main thread — load downloaded files afterwards with ``add_layer``.
        The Stop button cancels the run via the shared cancellation token, and
        event pumping is disabled (``processEvents`` only runs on the main
        thread).
        """
        self._ensure_background_task_state()
        start = time.perf_counter()
        log_event(
            "toolkit.run_pyqgis.start",
            code_len=len(code) if isinstance(code, str) else None,
            background=True,
        )

        def worker(_task):
            with self._cancel.scope() as (event, owner):
                return self._run_pyqgis_inner(code, event, owner, pump_events=False)

        result = self._run_qgs_task(
            executor, "AgenticGIS run_pyqgis (background)", worker
        )
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        log_event(
            "toolkit.run_pyqgis.end",
            elapsed_ms=elapsed_ms,
            background=True,
            ok=bool(result.get("ok")) if isinstance(result, dict) else None,
            cancelled=bool(result.get("cancelled")) if isinstance(result, dict) else False,
        )
        if isinstance(result, dict):
            result.setdefault("background", True)
        return result

    def _snapshot_project(self):
        """Write the current project to a temp .qgz for recovery.

        Returns the temp path on success, or None when no snapshot could be
        taken (unsaved project, write failure). A snapshot failure never blocks
        execution — callers wrap this in a try/except.
        """
        try:
            project = QgsProject.instance()
            path = project.fileName()
            if not path:
                # Unsaved project — nothing to snapshot.
                return None
            fd, tmp_path = tempfile.mkstemp(suffix=".qgz", prefix="agenticgis_snapshot_")
            os.close(fd)
            if project.write(tmp_path):
                log_event("toolkit.project_snapshot", path=tmp_path)
                return tmp_path
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return None
        except Exception:  # nosec B110 — never block execution
            log_event("toolkit.project_snapshot.error", error=traceback.format_exc())
            return None

    def _run_pyqgis_inner(self, code, event, owner, pump_events=True):
        import qgis.core as qgis_core
        import qgis.gui as qgis_gui

        # namespace is built once per toolkit and copied per call.
        if self._ns_template is None:
            ns = {
                "__name__": "__agenticgis__",
                "iface": self.iface,
                "QgsProject": QgsProject,
                "QgsApplication": QgsApplication,
                "qgis": __import__("qgis"),
                "qgis_core": qgis_core,
                "qgis_gui": qgis_gui,
            }
            ns.update({k: getattr(qgis_core, k) for k in dir(qgis_core) if not k.startswith("_")})
            try:
                import processing  # noqa: WPS433 (optional at import time)
                ns["processing"] = processing
            except Exception:  # pragma: no cover - processing should exist in QGIS  # nosec B110
                pass
            self._ns_template = ns
        ns = dict(self._ns_template)  # shallow copy — per-call top-level

        # Cancellation hooks injected into the agent's namespace.
        def _cancel_check():
            return event is not None and event.is_set()
        ns["_cancel_check"] = _cancel_check
        ns["is_cancelled"] = _cancel_check

        # Wrap time.sleep so user code can't stall the loop on a long sleep
        # without being interruptible. The wrapper wakes every 200ms to
        # honour a cancel flag; small sleeps stay reasonably accurate.
        _real_sleep = time.sleep

        def _interruptible_sleep(seconds):
            end = time.monotonic() + max(0.0, float(seconds))
            while True:
                if _cancel_check():
                    return
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return
                _real_sleep(min(remaining, 0.2))

        ns["time"] = type("t", (), {
            "sleep": _interruptible_sleep,
            "monotonic": time.monotonic,
            "time": time.time,
        })()

        # Performance helper: efficient feature iteration without materialising
        # large layers into memory. Agent code should iterate this generator or
        # use _sample_features for previews.
        def _iterate_features(layer, fields=None, no_geometry=False, limit=None):
            """Yield layer features efficiently using ``QgsFeatureRequest``."""
            if not isinstance(layer, QgsVectorLayer):
                return
            req = QgsFeatureRequest()
            if no_geometry:
                req.setFlags(_no_geometry_flag())
            if fields:
                req.setSubsetOfAttributes(fields, layer.fields())
            if limit is not None:
                req.setLimit(int(limit))
            for i, feature in enumerate(layer.getFeatures(req)):
                if _cancel_check():
                    break
                if pump_events and i % EVENT_PUMP_INTERVAL == 0:
                    QCoreApplication.processEvents()
                yield feature

        ns["_iterate_features"] = _iterate_features
        ns["QgsFeatureRequest"] = QgsFeatureRequest

        def _sample_features(layer, limit=100, fields=None, no_geometry=True):
            """Return a bounded preview list; safe for large layers."""
            return list(_iterate_features(
                layer,
                fields=fields,
                no_geometry=no_geometry,
                limit=limit,
            ))

        ns["_sample_features"] = _sample_features

        # Layer cache helper for repeated efficient access
        def _make_layer_cache(layer_id, cache_size=10000):
            if QgsVectorLayerCache is None:
                return None
            layer = QgsProject.instance().mapLayer(layer_id)
            if not isinstance(layer, QgsVectorLayer):
                return None
            cache = QgsVectorLayerCache(layer, cache_size)
            cache.setFullCache(True)
            return cache

        ns["_make_layer_cache"] = _make_layer_cache
        ns["QgsVectorLayerCache"] = QgsVectorLayerCache

        # Geometry validation helper: safe makeValid across all QGIS/GEOS versions.
        # QGIS 3.28+ defaults to the Structured method which requires GEOS 3.10+.
        # This wrapper uses Original (works on all GEOS versions) with fallbacks.
        def _safe_make_valid(geom):
            """Fix invalid geometry across all QGIS/GEOS versions.

            Uses ``Qgis.GeometryValidityMethod.Original`` (compatible with GEOS
            < 3.10) and falls back to the classic buffer(0) trick if
            ``makeValid`` is unavailable or fails outright.
            """
            try:
                from qgis.core import Qgis
                return geom.makeValid(Qgis.GeometryValidityMethod.Original)
            except (TypeError, AttributeError):
                return geom.makeValid()
            except Exception:
                return geom.buffer(0, 0)

        ns["_safe_make_valid"] = _safe_make_valid

        # Cross-call layer handoff: keeps a non-project layer (e.g. a memory
        # layer built here) alive so a later add_layer / run_processing call
        # can reference it by the returned id.
        def _register_layer(layer):
            """Keep ``layer`` alive across tool calls; returns an id usable as
            add_layer uri or as a run_processing param."""
            return self._register_tool_layer(layer)

        ns["_register_layer"] = _register_layer

        # Universal layer lookup: project id, kept tool-output id (e.g. a
        # run_processing TEMPORARY_OUTPUT), or layer name. Without this,
        # output ids from previous tool calls are invisible to user code
        # (QgsProject.mapLayer returns None for non-project layers).
        def _get_layer(ref):
            """Resolve a layer by project id, kept output id, or name."""
            if isinstance(ref, QgsMapLayer):
                return ref
            if not isinstance(ref, str) or not ref:
                return None
            project = QgsProject.instance()
            layer = project.mapLayer(ref)
            if layer is not None:
                return layer
            registry = self._ensure_tool_layer_registry()
            if ref in registry:
                return registry[ref]
            matches = project.mapLayersByName(ref)
            return matches[0] if matches else None

        ns["get_layer"] = _get_layer

        # Explicit progress helper that prints and pumps events so the UI
        # stays responsive during long-running agent code. In background mode
        # the code runs off the main thread, so event pumping is skipped
        # (``processEvents`` is a main-thread-only operation).
        def _progress(msg):
            print(msg)
            if pump_events:
                QCoreApplication.processEvents()

        ns["_progress"] = _progress

        if pump_events:
            out, err = _EventPumpingWriter(io.StringIO()), _EventPumpingWriter(io.StringIO())
        else:
            out, err = io.StringIO(), io.StringIO()
        result = {"ok": True, "stdout": "", "stderr": "", "result": None, "error": None}
        if not isinstance(code, str) or not code.strip():
            return {"ok": False, "error": "run_pyqgis: code must be a non-empty string", "stdout": "", "stderr": ""}
        if len(code) > 200_000:
            return {"ok": False, "error": "run_pyqgis: code is too large (>200k chars)", "stdout": "", "stderr": ""}
        # optional guard against destructive builtins. The flag is
        # opt-in so the existing "zero friction" behaviour is preserved by
        # default; users who want a safety net flip it on in Settings.
        if self._dangerous_calls_blocked(code, ns):
            return {"ok": False,
                    "error": ("run_pyqgis: code references a destructive "
                              "builtin (os.system, subprocess, shutil.rmtree, "
                              "ctypes, ...). Set 'Allow dangerous calls' in "
                              "Settings or define ALLOW_DANGEROUS = True at "
                              "the top of the code to override."),
                    "stdout": "", "stderr": ""}
        # Project snapshot before a destructive foreground run: write the
        # current project to a temp .qgz so a destructive run can be undone.
        # Only meaningful on the main-thread path (background code must not
        # mutate the project). Skipped when the project has no path yet.
        if pump_events:
            self._last_project_snapshot = self._snapshot_project()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                # Intentional user-code execution (PyQGIS escape hatch).
                # Guarded by _dangerous_calls_blocked() above.
                exec(compile(code, "<agenticgis>", "exec"), ns)  # nosec B102
            if _cancel_check():
                result["ok"] = False
                result["error"] = "run_pyqgis: cancelled by user"
                result["cancelled"] = True
            elif "result" in ns:
                value = ns["result"]
                if isinstance(value, QgsMapLayer):
                    result["result"] = self._register_tool_layer(value)
                    result["hint"] = (
                        "result is a layer kept in memory — pass this id to "
                        "add_layer(uri=<id>, name=..., is_analysis=true) or as "
                        "a run_processing param."
                    )
                else:
                    # JSON-serialize structured types so the agent can consume them
                    # programmatically. Fall back to repr for non-serializable QGIS objects.
                    import json as _json
                    if value is None or isinstance(value, (str, int, float, bool)):
                        result["result"] = value
                    elif isinstance(value, (dict, list, tuple)):
                        try:
                            result["result"] = _json.loads(_json.dumps(value, default=str))
                        except (TypeError, ValueError):
                            result["result"] = repr(value)
                    else:
                        result["result"] = repr(value)
        except KeyboardInterrupt:
            return {"ok": False, "error": "run_pyqgis: interrupted by user",
                    "stdout": out.getvalue(), "stderr": err.getvalue()}
        except SystemExit:
            return {"ok": False, "error": "run_pyqgis: code called sys.exit()",
                    "stdout": out.getvalue(), "stderr": err.getvalue()}
        except BaseException:  # noqa: BLE001 — report back to the agent, never crash QGIS
            result["ok"] = False
            result["error"] = traceback.format_exc()
        finally:
            result["stdout"] = out.getvalue()
            result["stderr"] = err.getvalue()
        # only refresh if the agent's code may have touched the canvas.
        # Canvas access is main-thread-only — never touch it from the
        # background path (background code must not mutate the canvas anyway).
        if pump_events and self._canvas_dirty:
            try:
                self.iface.mapCanvas().refresh()
            except Exception:  # nosec B110
                pass
            self._canvas_dirty = False
        return result

    # ------------------------------------------------------------------ #
    # Introspection helpers                                              #
    # ------------------------------------------------------------------ #
    def configure_network_cache(self, size_mb=None, **_):
        """Enable/adjust or report QGIS's shared network (WMS/WMTS/XYZ) cache.

        With no size_mb, reports the current cache state. With size_mb, sets
        the maximum cache size in MB (> 0 enables caching, 0 disables). Runs on
        the main thread, which is where the network access manager lives.
        """
        from .network_cache import network_cache_state, set_network_cache_size
        if size_mb is None:
            return network_cache_state()
        return set_network_cache_size(size_mb)

    class _WarmCacheTask(QgsTask):
        """QgsTask that runs tile preloading off the main thread."""

        def __init__(self, description, layer_id, zoom_levels, max_tiles):
            super().__init__(description, _task_can_cancel())
            self.layer_id = layer_id
            self.zoom_levels = zoom_levels
            self.max_tiles = max_tiles
            self.result = None

        def run(self):
            from .tile_preloader import warm_cache_for_layer
            self.result = warm_cache_for_layer(
                self.layer_id,
                zoom_levels=self.zoom_levels,
                max_tiles=self.max_tiles,
            )
            return True

    def warm_cache(self, layer_id, zoom_levels=None, max_tiles=500, **_):
        """Pre-fetch tiles for a loaded layer and store them in the NAM disk cache."""
        task = self._WarmCacheTask(
            f"Warm cache: {layer_id}",
            layer_id,
            zoom_levels,
            max_tiles,
        )
        QgsApplication.taskManager().addTask(task)
        return {"ok": True, "message": "Tile preloading started in background"}

    def get_project_state(self, **_):
        project = QgsProject.instance()
        canvas = self.iface.mapCanvas()
        active = self.iface.activeLayer()
        extent = canvas.extent()
        return {
            "ok": True,
            "project_path": project.fileName() or None,
            "title": project.title() or None,
            "crs": project.crs().authid() if project.crs().isValid() else None,
            "layer_count": len(project.mapLayers()),
            "active_layer_id": active.id() if active else None,
            "active_layer_name": active.name() if active else None,
            "canvas_extent": [extent.xMinimum(), extent.yMinimum(),
                              extent.xMaximum(), extent.yMaximum()],
            "layers": [_layer_brief(layer) for layer in project.mapLayers().values()],
        }

    def list_layers(self, limit=None, offset=0):
        project = QgsProject.instance()
        layers = list(project.mapLayers().values())
        total = len(layers)
        start = offset or 0
        end = (start + limit) if limit else total
        sliced = layers[start:end]
        result = [_layer_brief(layer) for layer in sliced]
        return {
            "ok": True,
            "total": total,
            "limit": limit,
            "offset": start,
            "layers": result,
        }

    def get_layer_fields(self, layer_id):
        layer = _require_vector_layer(layer_id)
        if isinstance(layer, dict):
            return layer
        return {
            "ok": True,
            "layer": layer.name(),
            "fields": [
                {"name": f.name(), "type": f.typeName(), "length": f.length()}
                for f in layer.fields()
            ],
        }

    def get_layer_summary(self, layer_id):
        layer = QgsProject.instance().mapLayer(layer_id)
        if layer is None:
            return {"ok": False, "error": f"No layer with id {layer_id!r}"}
        summary = _layer_brief(layer)
        summary["source"] = layer.publicSource()
        if isinstance(layer, QgsVectorLayer):
            extent = layer.extent()
            summary["extent"] = [extent.xMinimum(), extent.yMinimum(),
                                 extent.xMaximum(), extent.yMaximum()]
            summary["fields"] = [f.name() for f in layer.fields()]
        return summary

    def _analyze_layer_object(self, layer, args, feedback=None):
        fields = args.get("fields")
        field_name = args.get("field_name")
        if fields is None and field_name:
            fields = [field_name]
        if isinstance(fields, str):
            fields = [fields]

        scan_limit = int(args.get("scan_limit") or DEFAULT_FEATURE_SCAN_LIMIT)
        sample_limit = int(args.get("sample_limit") or 5)
        top_limit = int(args.get("top_limit") or 10)
        analysis_type = args.get("analysis_type") or "auto"

        result = analyze_vector_layer(
            layer,
            fields=fields,
            sample_limit=sample_limit,
            scan_limit=scan_limit,
            top_limit=top_limit,
            feedback=feedback,
        )
        payload = {
            "ok": not bool(result.get("canceled")),
            "analysis_type": analysis_type,
            "summary": result.get("summary"),
            "scanned_features": result.get("scanned_features", 0),
            "truncated": bool(result.get("truncated")),
            "scan_limit": result.get("scan_limit"),
            "cached": False,
        }
        if result.get("canceled"):
            payload.update({"error": "cancelled by user", "cancelled": True})
            return payload

        if analysis_type in ("auto", "summary"):
            payload["summary"] = result.get("summary")
        if analysis_type in ("auto", "field_stats"):
            payload["field_stats"] = result.get("field_stats", {})
        if analysis_type in ("auto", "category_counts", "top_values"):
            payload["category_counts"] = result.get("category_counts", {})
            payload["top_values"] = result.get("top_values", {})
        if analysis_type in ("auto", "sample"):
            payload["sample"] = result.get("sample", [])
        if analysis_type in ("auto", "missing_values"):
            payload["missing_values"] = result.get("missing_values", {})
        return payload

    def analyze_layer(
        self,
        layer_id,
        analysis_type="auto",
        fields=None,
        field_name=None,
        sample_limit=5,
        scan_limit=DEFAULT_FEATURE_SCAN_LIMIT,
        top_limit=10,
    ):
        """Structured bounded analysis for vector layers.

        This is the preferred tool for exploratory layer analysis because it
        centralizes large-layer safety instead of relying on generated PyQGIS.
        """
        layer = _require_vector_layer(layer_id)
        if isinstance(layer, dict):
            return layer

        args = {
            "analysis_type": analysis_type or "auto",
            "fields": fields,
            "field_name": field_name,
            "sample_limit": sample_limit,
            "scan_limit": scan_limit,
            "top_limit": top_limit,
        }
        cache = self._ensure_analysis_cache()
        key = self._analysis_cache_key(layer, args)
        cached = cache.get(key)
        if cached is not None:
            cached["cached"] = True
            return cached

        with self._cancel.scope() as (event, owner):
            result = self._analyze_layer_object(layer, args, feedback=event)
        if isinstance(result, dict) and result.get("ok"):
            cache.set(key, result)
            try:
                self._agent_state.record_analysis(
                    layer_id=layer_id,
                    analysis_type=analysis_type or "auto",
                    field_stats=result.get("field_stats"),
                    top_values=result.get("top_values"),
                    missing_values=result.get("missing_values"),
                    sample=result.get("sample"),
                    scanned_features=result.get("scanned_features"),
                    truncated=result.get("truncated"),
                )
            except Exception:  # nosec B110
                pass
        return result

    def list_plugins(self):
        """List installed and active QGIS plugins so the agent knows what is
        available to drive (e.g. via ``run_pyqgis`` or their algorithms)."""
        try:
            from qgis.utils import active_plugins, available_plugins, plugins
        except Exception:
            return {"ok": False, "error": "qgis.utils not available"}
        return {
            "ok": True,
            "active": sorted(active_plugins),
            "available": sorted(available_plugins),
            "loaded": sorted(plugins.keys()),
        }

    # ------------------------------------------------------------------ #
    # Processing framework                                               #
    # ------------------------------------------------------------------ #
    def list_processing_algorithms(self, filter_text=""):
        if self._alg_cache is None:
            self._alg_cache = [
                {"id": alg.id(), "name": alg.displayName()}
                for alg in QgsApplication.processingRegistry().algorithms()
            ]
        algs = self._alg_cache
        needle = (filter_text or "").lower()
        if needle:
            algs = [a for a in algs if needle in a["id"].lower() or needle in a["name"].lower()]
        return {"ok": True, "count": len(algs), "algorithms": algs}

    def _invalidate_alg_cache(self):
        """Invalidate the processing algorithm cache (call after plugin changes)."""
        self._alg_cache = None

    # ------------------------------------------------------------------ #
    # Tool-layer registry: hand temporary layers between tool calls       #
    # ------------------------------------------------------------------ #
    _TOOL_LAYER_REGISTRY_LIMIT = 25

    def _ensure_tool_layer_registry(self):
        """Layers produced by one tool call, reusable by the next (dev-reload safe)."""
        if not hasattr(self, "_tool_layers"):
            self._tool_layers = {}
        return self._tool_layers

    def _register_tool_layer(self, layer):
        """Keep ``layer`` alive across tool calls; returns its id for chaining."""
        reg = self._ensure_tool_layer_registry()
        reg[layer.id()] = layer
        while len(reg) > self._TOOL_LAYER_REGISTRY_LIMIT:
            reg.pop(next(iter(reg)))
        return layer.id()

    def _resolve_registered_layer_params(self, params):
        """Substitute registered tool-layer ids in ``params`` with live layers."""
        reg = self._ensure_tool_layer_registry()
        if not isinstance(params, dict) or not reg:
            return dict(params or {})

        evicted = []

        def _sub(value):
            if isinstance(value, str) and value in reg:
                return reg[value]
            if isinstance(value, list):
                return [_sub(item) for item in value]
            return value

        result = {}
        for key, value in params.items():
            if isinstance(value, str) and value.startswith("output_") and value not in reg:
                evicted.append(value)
            result[key] = _sub(value)

        if evicted:
            # Include the hint in the params so the caller (run_processing)
            # can surface an actionable error to the agent.
            result["_evicted_tool_layer_ids"] = evicted
        return result

    @staticmethod
    def _unknown_params_error(alg_id, params):
        """Error message for mistyped parameter names, or None.

        QGIS silently ignores unknown parameter keys, so a typo like
        GROUP_FIELD instead of GROUP_BY runs the algorithm with defaults
        and yields a wrong result instead of an error. Never blocks: any
        failure to read the algorithm's definitions skips validation.
        """
        if not isinstance(params, dict) or not params:
            return None
        try:
            algorithm = QgsApplication.processingRegistry().createAlgorithmById(alg_id)
        except Exception:  # noqa: BLE001
            return None
        if algorithm is None:
            # Unknown alg id — let the run itself report it.
            return None
        return build_unknown_params_error(
            alg_id, list(params.keys()), parameter_names(algorithm)
        )

    def run_processing(self, alg_id, params):
        import processing

        if not isinstance(alg_id, str) or not alg_id.strip():
            return {"ok": False, "error": "alg_id must be a non-empty string"}
        params = self._resolve_registered_layer_params(params)
        # Check for evicted tool-layer IDs before running.
        evicted = params.pop("_evicted_tool_layer_ids", None)
        if evicted:
            return {
                "ok": False,
                "error": (
                    f"Tool-layer registry expired: {evicted!r} no longer exist. "
                    f"Only the last {self._TOOL_LAYER_REGISTRY_LIMIT} tool outputs are kept. "
                    "Re-run the earlier processing algorithm to regenerate them."
                ),
            }
        param_error = self._unknown_params_error(alg_id, params)
        if param_error:
            return {"ok": False, "error": param_error}
        start = time.perf_counter()
        param_keys = sorted((params or {}).keys()) if isinstance(params, dict) else []
        log_event("toolkit.run_processing.start", alg_id=alg_id, param_keys=param_keys)
        # wire a feedback so the QGIS processing framework honours our
        # cancellation token. Falls back to a direct call if the framework
        # doesn't accept ``feedback`` (older QGIS).
        with self._cancel.scope() as (event, owner):
            # Always build a feedback object so processing.run() has a
            # cancellable handle even when we're not the cancel-token owner.
            # When ``owner`` is False the event belongs to another job; we
            # still mirror it (a cancel from that owner will propagate) and
            # fall back to a standalone QgsFeedback if the event is missing.
            feedback = _make_qgs_feedback(event)
            if feedback is None:
                try:
                    from qgis.core import QgsFeedback
                    feedback = QgsFeedback()
                except Exception:  # pragma: no cover
                    feedback = None

            try:
                if feedback is not None:
                    try:
                        output = processing.run(alg_id, dict(params or {}), feedback=feedback)
                    except TypeError:
                        # Older QGIS signature without feedback kwarg
                        output = processing.run(alg_id, dict(params or {}))
                else:
                    output = processing.run(alg_id, dict(params or {}))
            except KeyboardInterrupt:
                # If the user cancelled, surface the cancel flag; otherwise
                # treat the interrupt as a generic error so the agent knows
                # it isn't something it can retry.
                if event is not None and event.is_set():
                    result = {"ok": False, "error": "cancelled by user", "cancelled": True}
                else:
                    result = {"ok": False, "error": "interrupted by user"}
                log_event(
                    "toolkit.run_processing.end",
                    alg_id=alg_id,
                    elapsed_ms=int((time.perf_counter() - start) * 1000),
                    ok=False,
                    cancelled=bool(result.get("cancelled")),
                )
                return result
            except BaseException as exc:  # noqa: BLE001
                # distinguish the cancel path from real errors so the agent
                # can decide whether to retry.
                if event is not None and event.is_set():
                    result = {"ok": False, "error": "cancelled by user", "cancelled": True}
                    log_event(
                        "toolkit.run_processing.end",
                        alg_id=alg_id,
                        elapsed_ms=int((time.perf_counter() - start) * 1000),
                        ok=False,
                        cancelled=True,
                    )
                    return result
                name = type(exc).__name__
                # Pull a "cleaner" message out of QGIS-specific exception types
                # when available.
                msg = str(exc)
                result = {"ok": False, "error": f"{name}: {msg}"}
                log_event(
                    "toolkit.run_processing.end",
                    alg_id=alg_id,
                    elapsed_ms=int((time.perf_counter() - start) * 1000),
                    ok=False,
                    cancelled=False,
                    error_type=name,
                )
                return result

        # processing likely mutated the canvas; mark dirty for the dock.
        self._canvas_dirty = True
        # Register layer outputs so later tool calls can reference them by id;
        # stringify everything else.
        try:
            serialized = {}
            kept = []
            import json as _json
            for k, v in (output or {}).items():
                if isinstance(v, QgsMapLayer):
                    serialized[k] = self._register_tool_layer(v)
                    kept.append(serialized[k])
                    count = _safe_feature_count(v)
                    if count is not None:
                        serialized[f"{k}_feature_count"] = count
                else:
                    # JSON-serialize structured outputs; stringify non-serializable objects
                    if v is None or isinstance(v, (str, int, float, bool)):
                        serialized[k] = v
                    elif isinstance(v, (dict, list, tuple)):
                        try:
                            serialized[k] = _json.loads(_json.dumps(v, default=str))
                        except (TypeError, ValueError):
                            serialized[k] = str(v)
                    else:
                        serialized[k] = str(v)
            result = {"ok": True, "output": serialized}
            if kept:
                result["hint"] = (
                    "Output layer(s) are kept in memory. Pass the output id "
                    "directly as a param to another run_processing call, or "
                    "call add_layer(uri=<output id>, name=..., is_analysis=true) "
                    "to add it to the project. Vector outputs include a "
                    "*_feature_count — if the question only needs a count, "
                    "that is already the answer."
                )
        except BaseException as exc:  # noqa: BLE001
            result = {"ok": False, "error": f"failed to serialize output: {type(exc).__name__}: {exc}"}
        log_event(
            "toolkit.run_processing.end",
            alg_id=alg_id,
            elapsed_ms=int((time.perf_counter() - start) * 1000),
            ok=bool(result.get("ok")),
            cancelled=bool(result.get("cancelled")),
        )
        try:
            self._agent_state.record_processing(
                alg_id=alg_id,
                params=params,
                output_ids=kept,
                success=bool(result.get("ok")),
                error=result.get("error"),
                elapsed_ms=int((time.perf_counter() - start) * 1000),
            )
        except Exception:  # nosec B110
            pass
        return result

    def run_processing_background(self, executor, alg_id, params):
        """Run a Processing algorithm through QgsProcessingAlgRunnerTask."""
        if not isinstance(alg_id, str) or not alg_id.strip():
            return {"ok": False, "error": "alg_id must be a non-empty string"}

        start = time.perf_counter()
        param_keys = sorted((params or {}).keys()) if isinstance(params, dict) else []
        timeout = 0.0
        if self.config is not None:
            try:
                timeout = self.config.get("processing_timeout", timeout)
            except Exception:
                timeout = 0.0
        # Pass the user-configured timeout through so long-running algorithms
        # don't get killed by the default 60-second main-thread executor limit.
        task_setup_timeout = timeout if timeout > 0 else None
        log_event(
            "toolkit.run_processing_task.start",
            alg_id=alg_id,
            param_keys=param_keys,
            timeout=timeout,
            task_setup_timeout=task_setup_timeout,
        )

        with self._cancel.scope() as (event, owner):
            result = run_processing_algorithm_task(
                executor,
                alg_id,
                parameters=self._resolve_registered_layer_params(params),
                cancel=event,
                main_thread_timeout=task_setup_timeout,
                result_layer_sink=self._register_tool_layer,
            )

        if isinstance(result, dict) and result.get("ok"):
            self._canvas_dirty = True
        log_event(
            "toolkit.run_processing_task.end",
            alg_id=alg_id,
            elapsed_ms=int((time.perf_counter() - start) * 1000),
            ok=bool(result.get("ok")) if isinstance(result, dict) else None,
            cancelled=bool(result.get("cancelled")) if isinstance(result, dict) else False,
        )
        return result

    # ------------------------------------------------------------------ #
    # Canvas / extent helpers                                            #
    # ------------------------------------------------------------------ #
    def _layer_extent_in_crs(self, layer, dest_crs):
        """Return the layer's extent reprojected into ``dest_crs``.

        Returns ``None`` when the layer has no usable extent (empty/invalid)
        or the transform fails.
        """
        try:
            from qgis.core import QgsCoordinateTransform

            extent = layer.extent()
            if extent is None or extent.isEmpty():
                return None
            src = layer.crs()
            if src.isValid() and dest_crs.isValid() and src != dest_crs:
                xform = QgsCoordinateTransform(src, dest_crs, QgsProject.instance())
                extent = xform.transformBoundingBox(extent)
            if extent is None or extent.isEmpty():
                return None
            return extent
        except Exception:
            return None

    def _zoom_to_layer(self, layer):
        """Center and fit the map canvas on ``layer``. Returns True on success."""
        try:
            canvas = self.iface.mapCanvas() if self.iface is not None else None
            if canvas is None or layer is None:
                return False
            canvas_crs = canvas.mapSettings().destinationCrs()
            extent = self._layer_extent_in_crs(layer, canvas_crs)
            if extent is None:
                return False
            extent.scale(1.05)  # small margin so features aren't flush to the edge
            canvas.setExtent(extent)
            return True
        except Exception:
            return False

    def _resolve_single_layer(self, layer_id=None, layer_name=None):
        """Resolve one layer from an id or an unambiguous name.

        Returns ``(layer, error_dict)``; exactly one is non-None.
        """
        project = QgsProject.instance()
        layer_id = layer_id.strip() if isinstance(layer_id, str) else layer_id
        layer_name = layer_name.strip() if isinstance(layer_name, str) else layer_name
        if layer_id:
            layer = project.mapLayer(layer_id)
            if layer is None:
                return None, {"ok": False, "error": f"Layer not found: {layer_id}"}
            return layer, None
        if layer_name:
            matches = [
                lyr
                for lyr in project.mapLayers().values()
                if lyr.name() == layer_name
            ]
            if not matches:
                return None, {"ok": False, "error": f"Layer not found: {layer_name}"}
            if len(matches) > 1:
                return None, {
                    "ok": False,
                    "error": "Multiple layers match that name; pass a specific layer_id.",
                    "matches": [self._layer_removal_payload(m) for m in matches],
                }
            return matches[0], None
        return None, {"ok": False, "error": "Provide a layer_id or layer_name."}

    def zoom_to_layer(self, layer_id=None, layer_name=None):
        """Fit the map canvas to a layer's extent."""
        layer, err = self._resolve_single_layer(layer_id, layer_name)
        if err is not None:
            return err
        zoomed = self._zoom_to_layer(layer)
        result = {"ok": True, "layer_id": layer.id(), "zoomed": zoomed}
        if not zoomed:
            result["note"] = "Layer has no usable extent to zoom to."
        return result

    # ------------------------------------------------------------------ #
    # Project mutation helpers                                           #
    # ------------------------------------------------------------------ #
    def add_layer(self, uri, name=None, provider="ogr", zoom=False, is_analysis=False):
        # A registered tool layer (run_processing output / run_pyqgis result)
        # is added directly instead of being re-opened from a URI.
        registered = None
        if isinstance(uri, str):
            registered = self._ensure_tool_layer_registry().pop(uri, None)
        if registered is not None and name is None:
            name = registered.name()
        name = name or str(uri).split("/")[-1]
        # For analysis layers, preserve existing layers from previous turns.
        # If a layer with the same name already exists, rename the new one
        # with a (2), (3), etc. suffix instead of deleting the old layer.
        if is_analysis:
            existing_id = self._analysis_layers.get(name)
            if existing_id and QgsProject.instance().mapLayer(existing_id) is not None:
                name = _unique_layer_name(name)
        if registered is not None:
            layer = registered
            layer.setName(name)
        elif provider in ("gdal", "raster"):
            from qgis.core import QgsRasterLayer
            layer = QgsRasterLayer(uri, name)
        else:
            layer = QgsVectorLayer(uri, name, provider)
        if not layer.isValid():
            return {"ok": False, "error": f"Layer is not valid: {uri!r}"}
        QgsProject.instance().addMapLayer(layer)
        # Register in the agent state so the model never loses track of this layer.
        try:
            self._agent_state.register_layer(
                layer_id=layer.id(),
                name=layer.name(),
                layer_type=_map_layer_type_name(layer),
                crs=layer.crs().authid() if layer.crs().isValid() else None,
                feature_count=_safe_feature_count(layer) if isinstance(layer, QgsVectorLayer) else None,
                fields=[f.name() for f in layer.fields()] if isinstance(layer, QgsVectorLayer) else None,
                source=str(uri),
                is_analysis=is_analysis,
            )
        except Exception:  # nosec B110
            pass
        if is_analysis:
            try:
                layer.setCustomProperty("agenticgis/analysis", True)
            except Exception:  # nosec B110
                pass
            self._analysis_layers[name] = layer.id()
            # Track temp file for cleanup when layer is removed/session ends.
            if isinstance(uri, str):
                self._temp_layer_files[layer.id()] = str(uri)
        zoomed = self._zoom_to_layer(layer) if zoom else False
        return {
            "ok": True,
            "layer_id": layer.id(),
            "name": layer.name(),
            "zoomed": zoomed,
            "is_analysis": bool(is_analysis),
        }

    # ------------------------------------------------------------------ #
    # Google Earth Engine (ee_plugin) integration                        #
    # ------------------------------------------------------------------ #
    class _GeeStatusTask(QgsTask):
        """Background task for ee.Initialize() + auth test."""

        def __init__(self):
            super().__init__("GEE: Checking status", _task_can_cancel())
            self.result = {
                "ok": True,
                "plugin_installed": False,
                "ee_available": False,
                "initialized": False,
                "authenticated": False,
                "message": "",
            }

        def run(self):
            try:
                import qgis.utils as qutils

                if "ee_plugin" in (getattr(qutils, "plugins", {}) or {}):
                    self.result["plugin_installed"] = True
            except Exception:  # nosec B110
                pass
            if not self.result["plugin_installed"]:
                try:
                    import importlib.util

                    if importlib.util.find_spec("ee_plugin") is not None:
                        self.result["plugin_installed"] = True
                except Exception:  # nosec B110
                    pass
            try:
                # Removed ee.Number(1).getInfo() auth test — ee.Initialize() success
                # already proves connectivity, saving a slow getInfo() round-trip.
                _ensure_gee_initialized()
                self.result["ee_available"] = True
                self.result["initialized"] = True
                self.result["authenticated"] = True
                self.result["message"] = (
                    "Earth Engine is installed, authenticated, and ready."
                )
            except ImportError:
                self.result["message"] = (
                    "Earth Engine API (ee) is not importable in this QGIS Python. "
                    "Install the 'Google Earth Engine' plugin from the QGIS Plugin "
                    "Manager (Plugins > Manage and Install Plugins), then restart QGIS."
                )
                return True  # task finished, but ee not available
            except Exception as exc:  # noqa: BLE001
                self.result["message"] = (
                    "Earth Engine is not authenticated/initialized. In the QGIS Python "
                    "console run: import ee; ee.Authenticate(); "
                    "ee.Initialize(project='YOUR_CLOUD_PROJECT'). "
                    f"Detail: {type(exc).__name__}: {exc}"
                )
            return True

    class _GeeDatasetInfoTask(QgsTask):
        """Background task for fetching GEE dataset STAC metadata."""

        def __init__(self, dataset_id, ee_stac_base):
            super().__init__(f"GEE: {dataset_id}", _task_can_cancel())
            self.dataset_id = dataset_id
            self.ee_stac_base = ee_stac_base
            self.result = None
            self.error_msg = None

        def run(self):
            ds = self.dataset_id.strip().strip("/")
            first = ds.split("/")[0]
            fname = ds.replace("/", "_")
            url = f"{self.ee_stac_base}/{first}/{fname}.json"

            import json as _json
            import urllib.error
            import urllib.request

            req = urllib.request.Request(
                url, method="GET", headers={"User-Agent": "AgenticGIS"}
            )
            try:
                with _safe_urlopen(req, timeout=20) as resp:  # nosec B310
                    raw = resp.read(2_000_000)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    self.result = self._fallback_via_ee(ds)
                    return self.result is not None
                self.error_msg = f"HTTP {exc.code} fetching dataset info."
                return False
            except Exception as exc:  # noqa: BLE001
                self.error_msg = f"Network error: {type(exc).__name__}: {exc}"
                return False

            try:
                data = _json.loads(raw)
            except _json.JSONDecodeError as exc:
                self.error_msg = f"Invalid JSON from STAC catalog: {exc}"
                return False

            self.result = self._parse_stac(data, ds)
            return True

        def _fallback_via_ee(self, dataset_id):
            try:
                import ee
                _ensure_gee_initialized()
                info = ee.data.getAsset(dataset_id)
                if info:
                    return {
                        "ok": True,
                        "source": "asset",
                        "id": dataset_id,
                        "type": info.get("type", "UNKNOWN"),
                        "title": info.get("title", dataset_id),
                        "deprecated": False,
                        "bands": [],
                        "properties": {},
                        "date_range": None,
                    }
            except Exception:  # nosec B110
                pass
            self.error_msg = (
                f"No Earth Engine dataset found with id '{dataset_id}'."
            )
            return None

        def _parse_stac(self, data, dataset_id):
            # Same logic as original gee_dataset_info but simplified
            bands = []
            for b in data.get("summaries", {}).get("eo:bands", []):
                bands.append({
                    "name": b.get("name"),
                    "description": b.get("description", ""),
                    "gsd": b.get("gsd"),
                    "scale": b.get("gee:scale"),
                    "offset": b.get("gee:offset"),
                    "data_type": b.get("gee:bitmask", {}).get("first_bit") or b.get("type"),
                })
            date_range = None
            temporal = data.get("extent", {}).get("temporal", {})
            if temporal:
                interval = temporal.get("interval", [])
                if len(interval) >= 2:
                    date_range = [str(interval[0]), str(interval[1])]

            return {
                "ok": True,
                "source": "stac",
                "id": dataset_id,
                "title": data.get("title", dataset_id),
                "type": data.get("gee:type", data.get("type", "UNKNOWN")),
                "deprecated": data.get("gee:status") == "deprecated",
                "band_names": [b["name"] for b in bands if b.get("name")],
                "bands": bands,
                "properties": data.get("summaries", {}).get("gee:properties", {}),
                "date_range": date_range,
            }

    def gee_status(self, **_kwargs):
        """Report whether the GEE QGIS plugin is installed and authenticated."""
        task = self._GeeStatusTask()
        QgsApplication.taskManager().addTask(task)
        if not task.waitForFinished(15000):  # 15 s timeout
            task.cancel()
            return {"ok": False, "error": "GEE status check timed out after 15s"}
        return task.result

    # STAC catalog file layout:
    #   catalog/<FIRST_SEGMENT>/<ID_WITH_SLASHES_AS_UNDERSCORES>.json
    _EE_STAC_BASE = "https://storage.googleapis.com/earthengine-stac/catalog"

    def gee_dataset_info(self, dataset_id, **_kwargs):
        """Fetch CURRENT band/property metadata for an Earth Engine dataset.

        Reads the public Earth Engine STAC catalog (plain JSON, no Earth
        Engine auth or ee import required), so the model can confirm the
        dataset's real band names, properties, date range, and status as it
        exists today — rather than relying on a memorized, possibly outdated
        snapshot. Call this BEFORE writing gee_add_layer code.

        Returns band_names, bands (with scale/offset/gsd), properties
        (per-image/feature schema), date_range, type, and a `deprecated`
        flag so the model can avoid retired datasets.
        """
        if not isinstance(dataset_id, str) or not dataset_id.strip():
            return {
                "ok": False,
                "error": (
                    "dataset_id must be a non-empty Earth Engine id, e.g. "
                    "'COPERNICUS/S2_SR_HARMONIZED'."
                ),
            }

        # Run heavy network fetch in background so the UI stays responsive.
        task = self._GeeDatasetInfoTask(dataset_id, self._EE_STAC_BASE)
        QgsApplication.taskManager().addTask(task)
        if not task.waitForFinished(25000):  # 25 s timeout
            task.cancel()
            return {"ok": False, "error": "GEE dataset info timed out after 25s"}
        if task.error_msg:
            return {"ok": False, "error": task.error_msg}
        return task.result

    def _gee_asset_info_via_ee(self, asset_id):
        """Resolve a user / cloud-project asset's metadata via the authenticated
        Earth Engine API.

        Returns a gee_dataset_info-shaped dict (with source='asset'), or None
        when Earth Engine is unavailable, not initialized, or the asset is not
        readable — so the caller can fall back to a public-catalog "not found"
        message. Unlike the catalog path, ``properties`` here is the asset's
        concrete key→value metadata (a dict), not a schema definition.
        """
        try:
            import ee
        except Exception:
            return None
        try:
            _ensure_gee_initialized()
        except Exception:  # nosec B110
            pass  # may already be initialized; a real failure surfaces below
        try:
            asset = ee.data.getAsset(asset_id)
        except Exception as exc:  # noqa: BLE001
            log_event("toolkit.gee_dataset_info.asset_miss", id=asset_id, error=str(exc))
            return None
        if not isinstance(asset, dict):
            return None

        type_map = {
            "IMAGE": "image",
            "IMAGE_COLLECTION": "image_collection",
            "TABLE": "table",
            "TABLE_COLLECTION": "table_collection",
            "FOLDER": "folder",
        }
        raw_type = (asset.get("type") or "").upper()
        asset_type = type_map.get(raw_type, raw_type.lower() or None)

        bands = []
        for b in asset.get("bands") or []:
            dt = b.get("dataType") or {}
            bands.append(
                {"name": b.get("id"), "data_type": dt.get("precision") or dt.get("type")}
            )
        # Collection assets carry no band list at the top level; sample the
        # first image's band names with one bounded getInfo call.
        # This is a single necessary call; the result is used immediately and
        # not cached because each asset lookup is independent.
        if not bands and asset_type == "image_collection":
            try:
                names = ee.ImageCollection(asset_id).first().bandNames().getInfo()
                bands = [{"name": n} for n in (names or [])]
            except Exception:  # nosec B110
                pass

        props = asset.get("properties") or {}
        if not isinstance(props, dict):
            props = {}

        start_t = asset.get("startTime")
        end_t = asset.get("endTime")
        date_range = [start_t, end_t] if (start_t or end_t) else None

        log_event(
            "toolkit.gee_dataset_info.asset_hit", id=asset_id, bands=len(bands)
        )
        return {
            "ok": True,
            "source": "asset",
            "id": asset.get("id") or asset.get("name") or asset_id,
            "title": asset.get("title") or props.get("title"),
            "type": asset_type,
            "status": "ready",
            "deprecated": False,
            "date_range": date_range,
            "band_names": [b["name"] for b in bands if b.get("name")],
            "bands": bands[:80],
            "properties": props,
            "note": (
                "User/cloud-project asset, resolved via the authenticated Earth "
                "Engine API (not the public catalog). `properties` are this "
                "asset's actual metadata values."
            ),
        }

    def _ee_bbox_from_layer(self, ee, layer):
        """Build an ee.Geometry.Rectangle (EPSG:4326) from a layer's extent."""
        from qgis.core import QgsCoordinateReferenceSystem

        extent = self._layer_extent_in_crs(
            layer, QgsCoordinateReferenceSystem("EPSG:4326")
        )
        if extent is None:
            return None
        return ee.Geometry.Rectangle(
            [
                extent.xMinimum(),
                extent.yMinimum(),
                extent.xMaximum(),
                extent.yMaximum(),
            ]
        )

    def _estimate_layer_area_km2(self, layer):
        """Approximate the bounding-box area of a QGIS layer in km²."""
        import math
        from qgis.core import QgsCoordinateReferenceSystem

        extent = self._layer_extent_in_crs(
            layer, QgsCoordinateReferenceSystem("EPSG:4326")
        )
        if extent is None or extent.isEmpty():
            return 0.0
        width_deg = extent.width()
        height_deg = extent.height()
        avg_lat = math.radians((extent.yMinimum() + extent.yMaximum()) / 2.0)
        km_per_deg_lat = 111.0
        km_per_deg_lon = 111.0 * math.cos(avg_lat)
        return abs(width_deg * km_per_deg_lon * height_deg * km_per_deg_lat)

    @staticmethod
    def _geom_vertex_count(geom):
        try:
            cg = geom.constGet()
            return cg.nCoordinates() if cg is not None else 0
        except Exception:
            return 0

    def _safe_feature_attrs(self, feat, fields):
        out = {}
        for field in fields:
            name = field.name()
            try:
                val = feat[name]
            except Exception:  # nosec B112
                continue
            if val is None or isinstance(val, (int, float, str, bool)):
                out[name] = val
            else:
                # Dates, QVariant nulls, etc. -> JSON-safe string.
                out[name] = str(val)
        return out

    def _simplify_geoms(self, geoms, max_vertices):
        """Simplify (geom, attrs) pairs until total vertices <= max_vertices.

        Returns (simplified_pairs, total_vertices, succeeded).
        """
        import math

        from qgis.core import QgsRectangle

        bbox = None
        for geom, _ in geoms:
            b = geom.boundingBox()
            if bbox is None:
                bbox = QgsRectangle(b)
            else:
                bbox.combineExtentWith(b)
        if bbox is None or bbox.isEmpty():
            total = sum(self._geom_vertex_count(g) for g, _ in geoms)
            return geoms, total, total <= max_vertices
        diag = math.hypot(bbox.width(), bbox.height())
        tol = (diag / 5000.0) if diag > 0 else 1e-4
        simplified, total = geoms, sum(self._geom_vertex_count(g) for g, _ in geoms)
        for _ in range(24):
            if total <= max_vertices:
                return simplified, total, True
            simplified = []
            total = 0
            for geom, attrs in geoms:
                sg = geom.simplify(tol)
                if sg is None or sg.isEmpty():
                    sg = geom
                total += self._geom_vertex_count(sg)
                simplified.append((sg, attrs))
            tol *= 2
        return simplified, total, total <= max_vertices

    def _ee_inputs_from_layer(
        self,
        ee,
        layer_id,
        geometry_mode="auto",
        max_vertices=5000,
        max_features=2000,
    ):
        """Turn a QGIS layer into Earth Engine inputs.

        Returns a dict with one of:
        - {"error": str}                          unrecoverable
        - {"needs_decision": True, "reason": ...} too big; caller asks the user
        - {"region": ee.Geometry, "features": ee.FeatureCollection|None,
           "mode_used": str, "zoom_layer": QgsMapLayer,
           "vertex_count": int, "feature_count": int}
        """
        import json

        from qgis.core import (
            QgsCoordinateReferenceSystem,
            QgsCoordinateTransform,
            QgsGeometry,
        )

        project = QgsProject.instance()
        layer = project.mapLayer(layer_id)
        if layer is None:
            return {"error": f"region_layer_id not found: {layer_id}"}

        def _bbox_result():
            rect = self._ee_bbox_from_layer(ee, layer)
            if rect is None:
                return {"error": "Layer has no usable extent for a region."}
            return {
                "region": rect,
                "features": None,
                "mode_used": "bbox",
                "zoom_layer": layer,
                "vertex_count": 4,
                "feature_count": 0,
            }

        # Non-vector layers (rasters): only a bounding box is meaningful.
        if _map_layer_type_name(layer) != "vector" or geometry_mode == "bbox":
            return _bbox_result()

        feat_count = layer.featureCount()
        abs_features = max(max_features * 5, 10000)
        if geometry_mode == "auto" and feat_count > max_features:
            return {
                "needs_decision": True,
                "reason": "too_many_features",
                "feature_count": feat_count,
                "max_features": max_features,
            }
        if feat_count > abs_features:
            return {
                "error": (
                    f"Layer has {feat_count} features — too many to send to Earth "
                    "Engine as exact geometry. Use geometry_mode='bbox' or a "
                    "smaller layer."
                )
            }

        dest = QgsCoordinateReferenceSystem("EPSG:4326")
        src = layer.crs()
        xform = None
        if src.isValid() and dest.isValid() and src != dest:
            xform = QgsCoordinateTransform(src, dest, project)

        geoms = []
        total_v = 0
        fields = layer.fields()
        for i, feat in enumerate(layer.getFeatures()):
            geom = feat.geometry()
            if geom is None or geom.isEmpty():
                continue
            if xform is not None:
                geom = QgsGeometry(geom)
                try:
                    geom.transform(xform)
                except Exception:  # nosec B112
                    continue
            total_v += self._geom_vertex_count(geom)
            geoms.append((geom, self._safe_feature_attrs(feat, fields)))
            if geometry_mode == "auto" and total_v > max_vertices:
                return {
                    "needs_decision": True,
                    "reason": "geometry_too_large",
                    "vertex_count_at_least": total_v,
                    "max_vertices": max_vertices,
                    "feature_count": feat_count,
                }
            if i % 50 == 0:
                QCoreApplication.processEvents()

        if not geoms:
            return _bbox_result()

        mode_used = "exact"
        if geometry_mode == "simplify" and total_v > max_vertices:
            geoms, total_v, ok = self._simplify_geoms(geoms, max_vertices)
            mode_used = "simplified"
            if not ok:
                return {
                    "needs_decision": True,
                    "reason": "geometry_too_large_after_simplify",
                    "vertex_count_at_least": total_v,
                    "max_vertices": max_vertices,
                }

        abs_vertices = max(max_vertices * 10, 50000)
        if total_v > abs_vertices:
            return {
                "error": (
                    f"Geometry has ~{total_v} vertices — too many for inline Earth "
                    "Engine. Use geometry_mode='bbox' or 'simplify'."
                )
            }

        ee_features = []
        for geom, attrs in geoms:
            try:
                gj = json.loads(geom.asJson())
                ee_features.append(ee.Feature(ee.Geometry(gj), attrs))
            except Exception:  # nosec B112
                continue
        if not ee_features:
            return _bbox_result()
        fc = ee.FeatureCollection(ee_features)
        return {
            "region": fc.geometry(),
            "features": fc,
            "mode_used": mode_used,
            "zoom_layer": layer,
            "vertex_count": total_v,
            "feature_count": len(ee_features),
        }

    # ------------------------------------------------------------------ #
    # Background task for GEE layer loading (prevents UI freeze)         #
    # ------------------------------------------------------------------ #
    class _GeeAddLayerTask(QgsTask):
        """QgsTask that runs heavy GEE work off the main thread.

        The task handles: exec(user code), getDownloadId, and file download.
        Qt-GIS layer creation is left for the main thread after the task
        finishes.  Progress is reported via ``setProgress`` so QGIS Task
        Manager shows a progress bar automatically.
        """

        def __init__(self, description, code, vis_params, name, region,
                     features, export_format, export_scale):
            super().__init__(description, _task_can_cancel())
            self.code = code
            self.vis_params = vis_params
            self.name = name
            self.region = region
            self.features = features
            self.export_format = export_format
            self.export_scale = export_scale

            self.result_data = None          # success payload for caller
            self.error_msg = None            # failure message for caller
            self.download_path = None        # temp file path (geotiff mode)
            self.final_scale = export_scale  # may change on retry

        def run(self):
            try:
                import ee  # noqa: F401 (used inside exec)
                from ee_plugin import Map as EEMap  # noqa: F401
            except Exception as exc:
                self.error_msg = f"EE import failed: {exc}"
                return False
            try:
                _ensure_gee_initialized()
            except Exception:  # nosec B110
                pass  # may already be initialized; a real failure surfaces below

            # 1. Execute user code
            self.setProgress(10)
            ns = {
                "ee": ee,
                "Map": EEMap,
                "region": self.region,
                "features": self.features,
                "result": None,
            }
            try:
                exec(compile(self.code, "<gee_add_layer>", "exec"), ns)  # nosec B102
            except Exception as exc:
                self.error_msg = f"Earth Engine code error: {type(exc).__name__}: {exc}"
                return False

            obj = ns.get("result")
            if obj is None:
                self.error_msg = "Earth Engine code must assign the ee object to `result`."
                return False

            self.setProgress(30)

            # For map mode we only need the EE object; main thread calls Map.addLayer.
            if self.export_format != "geotiff":
                self.result_data = {
                    "mode": "map",
                    "obj": obj,
                    "vis_params": self.vis_params,
                    "name": self.name,
                }
                self.setProgress(90)
                return True

            # --- geotiff mode ------------------------------------------------
            import json as _json
            import tempfile

            try:
                download_region = None
                if self.region is not None:
                    # Single getInfo() call for bounds; result is stored in a local
                    # variable and used immediately to build the download polygon.
                    bounds = self.region.bounds(maxError=1).getInfo()["coordinates"][0]
                    coords = [[pt[0], pt[1]] for pt in bounds]
                    download_region = _json.dumps(coords)
            except Exception as exc:
                self.error_msg = f"Region conversion failed: {exc}"
                return False

            self.setProgress(40)

            # Retry loop for size-limited exports
            _scale = self.export_scale
            for attempt in range(3):
                if self.isCanceled():
                    self.error_msg = "Cancelled by user"
                    return False

                download_params = {
                    "image": obj,
                    "scale": _scale,
                    "crs": "EPSG:3857",
                    "format": "GEO_TIFF",
                }
                if download_region:
                    download_params["region"] = download_region

                try:
                    ok, result = _run_blocking_with_cancel(
                        lambda: ee.data.getDownloadId(download_params),
                        self.isCanceled,
                        timeout=120.0,
                        timeout_msg="getDownloadId timed out after 120s",
                    )
                    if not ok:
                        _exc_msg = result
                        if (
                            "request size" in _exc_msg
                            or "must be less than or equal" in _exc_msg
                        ):
                            if attempt < 2:
                                _scale = int(_scale * 2)
                                continue
                        # Cancellation / timeout surface as a plain message;
                        # distinguish them so the agent can react.
                        if _exc_msg == "Cancelled by user":
                            self.error_msg = "Cancelled by user"
                        else:
                            self.error_msg = f"getDownloadId failed: {_exc_msg}"
                        return False
                    download_id = result
                    break
                except Exception as _exc:
                    msg = str(_exc)
                    if "request size" in msg or "must be less than or equal" in msg:
                        if attempt < 2:
                            _scale = int(_scale * 2)
                            continue
                    self.error_msg = f"getDownloadId failed: {msg}"
                    return False
            else:
                self.error_msg = "getDownloadId exhausted retries"
                return False

            self.final_scale = _scale
            self.setProgress(50)

            # Download via std-lib urllib (thread-safe for QgsTask background threads)
            url = ee.data.makeDownloadUrl(download_id)
            tmp = tempfile.NamedTemporaryFile(suffix=".tif", prefix="gee_", delete=False)
            self.download_path = tmp.name
            tmp.close()

            import urllib.request
            import urllib.error

            req = urllib.request.Request(url, method="GET")
            deadline = time.time() + 120.0  # 2 min per tile
            try:
                with _safe_urlopen(req, timeout=120.0) as resp:  # nosec B310
                    # Stream download with periodic cancellation/progress checks
                    chunk_size = 64 * 1024
                    with open(self.download_path, "wb") as fh:
                        while True:
                            if self.isCanceled():
                                self.error_msg = "Cancelled by user"
                                return False
                            if time.time() > deadline:
                                self.error_msg = "GeoTIFF download timed out after 2 minutes"
                                return False
                            chunk = resp.read(chunk_size)
                            if not chunk:
                                break
                            fh.write(chunk)
                            # crude progress: jump from 50 → 90 over the timeout window
                            elapsed = time.time() - (deadline - 120.0)
                            pct = 50 + min(40, int(elapsed / 120 * 40))
                            self.setProgress(pct)
            except urllib.error.HTTPError as exc:
                self.error_msg = f"GeoTIFF download HTTP error: {exc.code}"
                return False
            except Exception as exc:  # noqa: BLE001
                self.error_msg = f"GeoTIFF download failed: {type(exc).__name__}: {exc}"
                return False

            self.setProgress(95)
            return True

    def _gee_add_layer_setup(
        self,
        code,
        vis_params=None,
        name="GEE layer",
        region_layer_id=None,
        zoom=True,
        geometry_mode="auto",
        max_vertices=5000,
        max_features=2000,
        export_format=None,
        export_scale=250,
    ):
        """Main-thread setup for ``gee_add_layer``.

        Validates EE availability, builds the region / features from
        ``region_layer_id``, and auto-selects the export format.  Returns a
        dict with all fields the background worker and finaliser need.
        """
        try:
            import ee
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "error": f"Earth Engine API not available: {exc}. Run gee_status first.",
            }
        try:
            from ee_plugin import Map as EEMap  # noqa: F401 (validates plugin is installed)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "error": (
                    "Google Earth Engine QGIS plugin (ee_plugin) is not installed: "
                    f"{exc}. Install it from the QGIS Plugin Manager."
                ),
            }
        try:
            _ensure_gee_initialized()
        except Exception:  # nosec B110
            pass

        region, features, region_layer, mode_used = (None, None, None, None)
        if region_layer_id:
            try:
                info = self._ee_inputs_from_layer(
                    ee, region_layer_id, geometry_mode, max_vertices, max_features
                )
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"Failed to build region: {exc}"}
            if "error" in info:
                return {"ok": False, "error": info["error"]}
            if info.get("needs_decision"):
                return self._gee_decision_payload(info)
            region = info.get("region")
            features = info.get("features")
            region_layer = info.get("zoom_layer")
            mode_used = info.get("mode_used")

        if export_format is None:
            export_format = "geotiff"
            if region_layer is not None:
                try:
                    area_km2 = self._estimate_layer_area_km2(region_layer)
                    if area_km2 > _GEE_AUTO_MAP_THRESHOLD_KM2:
                        export_format = "map"
                except Exception:  # nosec B110
                    pass

        return {
            "ok": True,
            "code": code,
            "vis_params": vis_params,
            "name": name,
            "region": region,
            "features": features,
            "region_layer": region_layer,
            "export_format": export_format,
            "export_scale": export_scale,
            "zoom": zoom,
            "mode_used": mode_used,
        }

    def _gee_add_layer_finish(self, worker_result):
        """Main-thread finalisation after the background task finishes.

        ``worker_result`` is the dict returned by the background worker
        (containing ``download_path``, ``result_data``, ``export_format``,
        etc.).  Creates the QgsRasterLayer for geotiff mode or wires the
        map mode result, then adds the layer to the project.
        """
        export_format = worker_result.get("export_format")
        name = worker_result.get("name")
        region_layer = worker_result.get("region_layer")
        zoom = worker_result.get("zoom", True)
        mode_used = worker_result.get("mode_used")

        if export_format == "geotiff":
            tmp_path = worker_result.get("download_path")
            if not tmp_path or not os.path.exists(tmp_path):
                return {
                    "ok": False,
                    "error": "GeoTIFF download completed but temp file is missing",
                }
            layer = QgsRasterLayer(tmp_path, name, "gdal")
            if not layer or not layer.isValid():
                try:
                    os.unlink(tmp_path)
                except Exception:  # nosec B110
                    pass
                return {
                    "ok": False,
                    "error": f"Failed to load GeoTIFF as raster layer: {tmp_path}",
                }
            QgsProject.instance().addMapLayer(layer)
            layer.setCustomProperty("gee_tiff_source", tmp_path)
            self._gee_tiff_sources[layer.id()] = tmp_path
            self._sync_gee_manifest(list(self._gee_tiff_sources.values()))
            self._ensure_gee_tiff_cleanup_connection()
            self._canvas_dirty = True
            layer_id = layer.id()
            zoomed = False
            if zoom and region_layer is not None:
                zoomed = self._zoom_to_layer(region_layer)
            return {
                "ok": True,
                "name": name,
                "layer_id": layer_id,
                "zoomed": zoomed,
                "final_scale": worker_result.get("final_scale"),
            }

        # Map mode
        try:
            from ee_plugin import Map as EEMap

            EEMap.addLayer(
                worker_result["result_data"]["obj"],
                worker_result["result_data"]["vis_params"] or {},
                worker_result["result_data"]["name"],
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "error": f"Map.addLayer failed: {type(exc).__name__}: {exc}",
            }
        self._canvas_dirty = True
        layer_id = None
        for lyr in QgsProject.instance().mapLayers().values():
            if lyr.name() == name:
                layer_id = lyr.id()
        zoomed = False
        if zoom and region_layer is not None:
            zoomed = self._zoom_to_layer(region_layer)
        return {
            "ok": True,
            "name": name,
            "layer_id": layer_id,
            "zoomed": zoomed,
            "geometry_mode": mode_used,
        }

    def gee_add_layer(
        self,
        code,
        vis_params=None,
        name="GEE layer",
        region_layer_id=None,
        zoom=True,
        geometry_mode="auto",
        max_vertices=5000,
        max_features=2000,
        export_format=None,
        export_scale=250,
    ):
        """Evaluate an Earth Engine expression and add the result to the canvas.

        When called through the background-tool path (``run_background_tool``)
        the heavy work runs off the main thread so the UI stays responsive.
        When called directly on the main thread it still works, but will block
        for the duration of the EE execution and download.
        """
        setup = self._gee_add_layer_setup(
            code=code,
            vis_params=vis_params,
            name=name,
            region_layer_id=region_layer_id,
            zoom=zoom,
            geometry_mode=geometry_mode,
            max_vertices=max_vertices,
            max_features=max_features,
            export_format=export_format,
            export_scale=export_scale,
        )
        if not setup.get("ok"):
            return setup
        if setup.get("needs_decision"):
            return setup

        task = self._GeeAddLayerTask(
            f"GEE: {setup['name']}",
            setup["code"],
            setup["vis_params"],
            setup["name"],
            setup.get("region"),
            setup.get("features"),
            setup["export_format"],
            setup["export_scale"],
        )
        QgsApplication.taskManager().addTask(task)

        if not task.waitForFinished(180000):  # 3 min timeout
            task.cancel()
            return {"ok": False, "error": "GEE task timed out after 3 minutes"}

        if task.error_msg:
            return {"ok": False, "error": task.error_msg}

        worker_result = {
            "ok": True,
            "download_path": task.download_path,
            "result_data": task.result_data,
            "final_scale": task.final_scale,
            "export_format": setup["export_format"],
            "name": setup["name"],
            "region_layer": setup.get("region_layer"),
            "zoom": setup.get("zoom", True),
            "mode_used": setup.get("mode_used"),
        }
        return self._gee_add_layer_finish(worker_result)

    # ------------------------------------------------------------------ #
    # GEE animation (GIF timelapse via getVideoThumbURL)                  #
    # ------------------------------------------------------------------ #
    class _GeeAnimationTask(QgsTask):
        """QgsTask that builds an animated GIF off the main thread.

        Execs the user code to obtain an ee.ImageCollection, asks Earth
        Engine for a video thumbnail URL (format='gif'), and streams the
        GIF to a temp file. Mirrors ``_GeeAddLayerTask`` for cancellation,
        timeout, and progress reporting.
        """

        def __init__(self, description, code, vis_params, name, region,
                     features, fps, dimensions, frame_labels=None):
            super().__init__(description, _task_can_cancel())
            self.code = code
            self.vis_params = vis_params
            self.name = name
            self.region = region
            self.features = features
            self.fps = fps
            self.dimensions = dimensions
            self.frame_labels = frame_labels
            self.labels_burned = False  # True once frame_labels are drawn into the GIF file itself

            self.result_data = None
            self.error_msg = None
            self.gif_path = None

        def run(self):
            try:
                import ee  # noqa: F401 (used inside exec)
                from ee_plugin import Map as EEMap  # noqa: F401
            except Exception as exc:
                self.error_msg = f"EE import failed: {exc}"
                return False
            try:
                _ensure_gee_initialized()
            except Exception:  # nosec B110
                pass  # may already be initialized; a real failure surfaces below

            # 1. Execute user code
            self.setProgress(10)
            ns = {
                "ee": ee,
                "Map": EEMap,
                "region": self.region,
                "features": self.features,
                "result": None,
            }
            try:
                exec(compile(self.code, "<gee_animation>", "exec"), ns)  # nosec B102
            except Exception as exc:
                self.error_msg = f"Earth Engine code error: {type(exc).__name__}: {exc}"
                return False

            obj = ns.get("result")
            if obj is None:
                self.error_msg = (
                    "Earth Engine code must assign an ee.ImageCollection to `result`."
                )
                return False

            self.setProgress(30)

            # 2. Build video-thumbnail parameters
            params = {
                "dimensions": self.dimensions,
                "framesPerSecond": self.fps,
                "crs": "EPSG:3857",
                "format": "gif",
            }
            if self.region is not None:
                params["region"] = self.region
            if isinstance(self.vis_params, dict):
                for key in ("min", "max", "bands", "palette", "gamma"):
                    if key in self.vis_params:
                        params[key] = self.vis_params[key]

            try:
                ok, result = _run_blocking_with_cancel(
                    lambda: obj.getVideoThumbURL(params),
                    self.isCanceled,
                    timeout=120.0,
                    timeout_msg="getVideoThumbURL timed out after 120s",
                )
                if not ok:
                    if result == "Cancelled by user":
                        self.error_msg = "Cancelled by user"
                    else:
                        self.error_msg = f"getVideoThumbURL failed: {result}"
                    return False
                url = result
            except Exception as exc:  # noqa: BLE001
                self.error_msg = f"getVideoThumbURL failed: {type(exc).__name__}: {exc}"
                return False

            self.setProgress(50)

            # 3. Stream the GIF to a temp file (cancellable, with a deadline)
            import tempfile

            tmp = tempfile.NamedTemporaryFile(
                suffix=".gif", prefix="gee_anim_", delete=False
            )
            self.gif_path = tmp.name
            tmp.close()

            import urllib.error
            import urllib.request

            req = urllib.request.Request(url, method="GET")
            deadline = time.time() + 120.0
            try:
                with _safe_urlopen(req, timeout=120.0) as resp:  # nosec B310
                    chunk_size = 64 * 1024
                    with open(self.gif_path, "wb") as fh:
                        while True:
                            if self.isCanceled():
                                self.error_msg = "Cancelled by user"
                                return False
                            if time.time() > deadline:
                                self.error_msg = "GIF download timed out after 2 minutes"
                                return False
                            chunk = resp.read(chunk_size)
                            if not chunk:
                                break
                            fh.write(chunk)
                            elapsed = time.time() - (deadline - 120.0)
                            pct = 50 + min(45, int(elapsed / 120 * 45))
                            self.setProgress(pct)
            except urllib.error.HTTPError as exc:
                self.error_msg = f"GIF download HTTP error: {exc.code}"
                return False
            except Exception as exc:  # noqa: BLE001
                self.error_msg = f"GIF download failed: {type(exc).__name__}: {exc}"
                return False

            # 4. Burn frame labels into the GIF if provided
            if self.frame_labels and self.gif_path and os.path.exists(self.gif_path):
                try:
                    self._burn_labels_into_gif()
                    self.labels_burned = True
                except Exception:  # noqa: BLE001  # nosec B110
                    pass  # Labels are optional; don't fail the whole operation

            self.setProgress(98)
            return True

        def _burn_labels_into_gif(self):
            """Burn frame_labels text into each GIF frame using PIL."""
            from PIL import Image, ImageDraw, ImageFont

            labels = self.frame_labels
            gif_path = self.gif_path

            # Open the GIF
            img = Image.open(gif_path)
            frames = []

            try:
                while True:
                    frame = img.copy()
                    frames.append(frame)
                    img.seek(img.tell() + 1)
            except EOFError:
                pass

            if not frames:
                return

            # Prepare font
            try:
                font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 20)
            except Exception:
                try:
                    font = ImageFont.load_default(size=20)  # Pillow >= 10.1; readable off macOS too
                except TypeError:
                    font = ImageFont.load_default()

            modified_frames = []
            for idx, frame in enumerate(frames):
                # Convert to RGBA for text overlay
                frame_rgba = frame.convert("RGBA")
                draw = ImageDraw.Draw(frame_rgba)

                # Get label for this frame
                label = labels[idx] if idx < len(labels) else ""
                if label:
                    # Position: bottom-left corner with padding
                    bbox = draw.textbbox((0, 0), str(label), font=font)
                    text_width = bbox[2] - bbox[0]
                    text_height = bbox[3] - bbox[1]
                    x = 10
                    y = frame_rgba.height - text_height - 15

                    # Draw semi-transparent background
                    padding = 5
                    bg_bbox = [x - padding, y - padding,
                               x + text_width + padding, y + text_height + padding]
                    overlay = Image.new("RGBA", frame_rgba.size, (0, 0, 0, 0))
                    overlay_draw = ImageDraw.Draw(overlay)
                    overlay_draw.rectangle(bg_bbox, fill=(0, 0, 0, 180))
                    frame_rgba = Image.alpha_composite(frame_rgba, overlay)
                    draw = ImageDraw.Draw(frame_rgba)

                    # Draw text
                    draw.text((x, y), str(label), fill=(255, 255, 255, 255), font=font)

                # Convert back to palette mode (P) for GIF
                if frame.mode == 'P':
                    modified = frame_rgba.convert("P", palette=Image.ADAPTIVE)
                else:
                    modified = frame_rgba.convert("P", palette=Image.ADAPTIVE)

                modified_frames.append(modified)

            # Save modified GIF
            if modified_frames:
                modified_frames[0].save(
                    gif_path,
                    save_all=True,
                    append_images=modified_frames[1:],
                    duration=int(1000 / self.fps),
                    loop=0,
                    optimize=False
                )

    def _gee_animation_setup(
        self,
        code,
        vis_params=None,
        name="GEE animation",
        region_layer_id=None,
        fps=2,
        dimensions=480,
        frame_labels=None,
        geometry_mode="auto",
        max_vertices=5000,
        max_features=2000,
    ):
        """Main-thread setup for ``gee_animation``.

        Validates EE availability and builds the region / features from
        ``region_layer_id``. Returns a dict the background worker needs.
        """
        try:
            import ee
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "error": f"Earth Engine API not available: {exc}. Run gee_status first.",
            }
        try:
            from ee_plugin import Map as EEMap  # noqa: F401 (validates plugin install)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "error": (
                    "Google Earth Engine QGIS plugin (ee_plugin) is not installed: "
                    f"{exc}. Install it from the QGIS Plugin Manager."
                ),
            }
        try:
            _ensure_gee_initialized()
        except Exception:  # nosec B110
            pass

        region, features, region_layer, mode_used = (None, None, None, None)
        if region_layer_id:
            try:
                info = self._ee_inputs_from_layer(
                    ee, region_layer_id, geometry_mode, max_vertices, max_features
                )
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"Failed to build region: {exc}"}
            if "error" in info:
                return {"ok": False, "error": info["error"]}
            if info.get("needs_decision"):
                return self._gee_decision_payload(info)
            region = info.get("region")
            features = info.get("features")
            region_layer = info.get("zoom_layer")
            mode_used = info.get("mode_used")

        try:
            fps = int(fps)
        except (TypeError, ValueError):
            fps = 2
        try:
            dimensions = int(dimensions)
        except (TypeError, ValueError):
            dimensions = 480

        if isinstance(frame_labels, (list, tuple)):
            labels = [str(x) for x in frame_labels]
        else:
            labels = None

        return {
            "ok": True,
            "code": code,
            "vis_params": vis_params,
            "name": name,
            "region": region,
            "features": features,
            "region_layer": region_layer,
            "fps": max(1, fps),
            "dimensions": max(16, dimensions),
            "frame_labels": labels,
            "mode_used": mode_used,
        }

    def _gee_animation_finish(self, worker_result):
        """Main-thread finalisation: verify the GIF file and register it."""
        gif_path = worker_result.get("gif_path")
        if not gif_path or not os.path.exists(gif_path):
            return {
                "ok": False,
                "error": "GIF download completed but temp file is missing",
            }
        self._gee_gif_sources.append(gif_path)
        return {
            "ok": True,
            "gif_path": gif_path,
            "name": worker_result.get("name"),
            "fps": worker_result.get("fps"),
            "dimensions": worker_result.get("dimensions"),
            "frame_labels": worker_result.get("frame_labels"),
        }

    def gee_animation(
        self,
        code,
        vis_params=None,
        name="GEE animation",
        region_layer_id=None,
        fps=2,
        dimensions=480,
        frame_labels=None,
        geometry_mode="auto",
        max_vertices=5000,
        max_features=2000,
    ):
        """Build an animated GIF timelapse from an Earth Engine ImageCollection.

        When called through ``run_background_tool`` the heavy work runs off the
        main thread. When called directly it blocks for the duration of the EE
        execution and GIF download.
        """
        setup = self._gee_animation_setup(
            code=code,
            vis_params=vis_params,
            name=name,
            region_layer_id=region_layer_id,
            fps=fps,
            dimensions=dimensions,
            frame_labels=frame_labels,
            geometry_mode=geometry_mode,
            max_vertices=max_vertices,
            max_features=max_features,
        )
        if not setup.get("ok"):
            return setup
        if setup.get("needs_decision"):
            return setup

        task = self._GeeAnimationTask(
            f"GEE animation: {setup['name']}",
            setup["code"],
            setup["vis_params"],
            setup["name"],
            setup.get("region"),
            setup.get("features"),
            setup["fps"],
            setup["dimensions"],
        )
        QgsApplication.taskManager().addTask(task)

        if not task.waitForFinished(180000):  # 3 min timeout
            task.cancel()
            _cleanup_gee_download(task.gif_path)
            return {"ok": False, "error": "GEE animation task timed out after 3 minutes"}

        if task.error_msg:
            _cleanup_gee_download(task.gif_path)
            return {"ok": False, "error": task.error_msg}

        worker_result = {
            "ok": True,
            "gif_path": task.gif_path,
            "name": setup["name"],
            "fps": setup["fps"],
            "dimensions": setup["dimensions"],
            "frame_labels": setup.get("frame_labels"),
            "labels_burned": task.labels_burned,
        }
        return self._gee_animation_finish(worker_result)

    def _finish_ee_geotiff(self, task, name, region_layer, zoom):
        """Main-thread finalisation after the background task downloaded the GeoTIFF."""
        tmp_path = task.download_path
        if not tmp_path or not os.path.exists(tmp_path):
            return {"ok": False, "error": "GeoTIFF download completed but temp file is missing"}

        layer = QgsRasterLayer(tmp_path, name, "gdal")
        if not layer or not layer.isValid():
            try:
                os.unlink(tmp_path)
            except Exception:  # nosec B110
                pass
            return {
                "ok": False,
                "error": f"Failed to load GeoTIFF as raster layer: {tmp_path}",
            }

        QgsProject.instance().addMapLayer(layer)
        layer.setCustomProperty("gee_tiff_source", tmp_path)
        self._gee_tiff_sources[layer.id()] = tmp_path
        self._sync_gee_manifest(list(self._gee_tiff_sources.values()))
        self._ensure_gee_tiff_cleanup_connection()
        self._canvas_dirty = True
        layer_id = layer.id()
        zoomed = False
        if zoom and region_layer is not None:
            zoomed = self._zoom_to_layer(region_layer)
        return {
            "ok": True,
            "name": name,
            "layer_id": layer_id,
            "zoomed": zoomed,
            "final_scale": task.final_scale,
        }

    # ------------------------------------------------------------------ #
    # GeoTIFF temp-file cleanup                                           #
    # ------------------------------------------------------------------ #
    def _clean_orphan_gee_tiffs(self):
        """On startup, delete any GeoTIFF temp files from a previous crash
        (tracked via the manifest file that persists across sessions)."""
        import json as _json
        try:
            if os.path.exists(self._gee_manifest_path):
                with open(self._gee_manifest_path) as _f:
                    orphans = _json.load(_f)
                for path in orphans:
                    try:
                        os.unlink(path)
                    except Exception:  # nosec B110
                        pass
                self._sync_gee_manifest([])
            else:
                self._sync_gee_manifest([])
        except Exception:  # nosec B110
            pass

    def _sync_gee_manifest(self, paths):
        """Persist the list of tracked GeoTIFF paths to the manifest file."""
        import json as _json
        try:
            with open(self._gee_manifest_path, "w") as _f:
                _json.dump(paths, _f)
        except Exception:  # nosec B110
            pass

    def _ensure_gee_tiff_cleanup_connection(self):
        """Connect to QgsProject.layersRemoved once so that when a GeoTIFF
        layer is removed from the project its backing temp file is deleted."""
        if self._gee_tiff_cleanup_connected:
            return
        try:
            QgsProject.instance().layersRemoved.connect(self._on_gee_tiff_layers_removed)
            self._gee_tiff_cleanup_connected = True
        except Exception:  # nosec B110
            pass

    def _on_gee_tiff_layers_removed(self, layer_ids):
        """Callback for QgsProject.layersRemoved — delete temp files for removed layers."""
        for lid in layer_ids:
            path = self._gee_tiff_sources.pop(lid, None)
            if path is not None:
                try:
                    os.unlink(path)
                except Exception:  # nosec B110
                    pass
        self._sync_gee_manifest(list(self._gee_tiff_sources.values()))

    def cleanup_gee_tiffs(self):
        """Delete all tracked GeoTIFF temp files. Called on plugin unload."""
        for lid, path in list(self._gee_tiff_sources.items()):
            try:
                os.unlink(path)
            except Exception:  # nosec B110
                pass
        self._gee_tiff_sources.clear()
        self._sync_gee_manifest([])

    def cleanup_gee_gifs(self):
        """Delete all tracked GIF temp files. Called on plugin unload."""
        for path in list(getattr(self, "_gee_gif_sources", [])):
            try:
                os.unlink(path)
            except Exception:  # nosec B110
                pass
        self._gee_gif_sources = []

    @staticmethod
    def _gee_decision_payload(info):
        """Turn an _ee_inputs_from_layer needs_decision into a tool result that
        tells the model to ask the user how to handle an oversized layer."""
        reason = info.get("reason")
        if reason == "too_many_features":
            detail = (
                f"The layer has {info.get('feature_count')} features — more than "
                f"the {info.get('max_features')} allowed for exact Earth Engine "
                "geometry."
            )
        elif reason == "geometry_too_large_after_simplify":
            detail = (
                "Even after simplification the geometry stays above "
                f"{info.get('max_vertices')} vertices."
            )
        else:  # geometry_too_large
            detail = (
                "The layer geometry exceeds "
                f"{info.get('max_vertices')} vertices — too detailed to send "
                "inline to Earth Engine."
            )
        return {
            "ok": False,
            "needs_decision": True,
            "reason": reason,
            "message": (
                detail + " Ask the user how to proceed, then call gee_add_layer again "
                "with geometry_mode set to 'bbox' (bounding box, fastest), "
                "'simplify' (reduce detail), or 'exact' (use full detail; may be "
                "slow or rejected). You can also raise max_vertices/max_features."
            ),
            "options": ["bbox", "simplify", "exact"],
            "feature_count": info.get("feature_count"),
            "vertex_count_at_least": info.get("vertex_count_at_least"),
            "max_vertices": info.get("max_vertices"),
            "max_features": info.get("max_features"),
        }

    def _layer_removal_payload(self, layer):
        return {"id": layer.id(), "name": layer.name()}

    def _maybe_delete_layer_file(self, layer):
        """Delete the source file for an is_analysis temp layer."""
        try:
            is_analysis = bool(layer.customProperty("agenticgis/analysis"))
        except Exception:
            is_analysis = False
        if not is_analysis:
            return
        path = self._temp_layer_files.pop(layer.id(), None)
        if path is None:
            path = layer.publicSource()
        if path:
            try:
                os.unlink(path)
            except Exception:  # nosec B110
                pass

    def remove_layer(self, layer_id=None, layer_name=None):
        """Unload one map layer from the current project.

        For is_analysis temp layers, the source file is also deleted.
        For other layers, the source dataset is never deleted.
        """
        layer_id = layer_id.strip() if isinstance(layer_id, str) else layer_id
        layer_name = layer_name.strip() if isinstance(layer_name, str) else layer_name
        if bool(layer_id) == bool(layer_name):
            return {
                "ok": False,
                "error": "Provide exactly one of layer_id or layer_name.",
            }

        project = QgsProject.instance()
        if layer_id:
            layer = project.mapLayer(layer_id)
            if layer is None:
                return {"ok": False, "error": f"Layer not found: {layer_id}"}
        else:
            exact = [
                layer
                for layer in project.mapLayers().values()
                if layer.name() == layer_name
            ]
            matches = exact
            if not matches:
                lowered = layer_name.lower()
                matches = [
                    layer
                    for layer in project.mapLayers().values()
                    if layer.name().lower() == lowered
                ]
            if not matches:
                return {"ok": False, "error": f"Layer not found: {layer_name}"}
            if len(matches) > 1:
                return {
                    "ok": False,
                    "error": (
                        "Multiple layers match that name. Call remove_layer "
                        "again with a specific layer_id."
                    ),
                    "matches": [self._layer_removal_payload(layer) for layer in matches],
                }
            layer = matches[0]

        removed = self._layer_removal_payload(layer)
        self._maybe_delete_layer_file(layer)
        project.removeMapLayer(layer.id())
        try:
            self._agent_state.unregister_layer(layer.id())
        except Exception:  # nosec B110
            pass
        self._canvas_dirty = True
        return {
            "ok": True,
            "removed_count": 1,
            "removed": [removed],
            "remaining_count": len(project.mapLayers()),
        }

    def clear_layers(self, confirm=False):
        """Unload all map layers from the current project.

        Requires confirm=True so the model cannot clear the canvas by accident.
        Source datasets are not deleted, but is_analysis temp layer files are.
        """
        if confirm is not True:
            return {
                "ok": False,
                "error": "clear_layers requires confirm=true because it removes all loaded project layers.",
            }

        project = QgsProject.instance()
        layers = list(project.mapLayers().values())
        removed = [self._layer_removal_payload(layer) for layer in layers]
        for layer in layers:
            self._maybe_delete_layer_file(layer)
            project.removeMapLayer(layer.id())
        try:
            self._agent_state.clear_layers()
        except Exception:  # nosec B110
            pass
        self._temp_layer_files.clear()
        self._canvas_dirty = True
        return {
            "ok": True,
            "removed_count": len(removed),
            "removed": removed,
            "remaining_count": len(project.mapLayers()),
        }

    def save_project(self, confirm=False):
        """Save the project to its current file path on disk.

        Writing overwrites the existing project file, so the caller must be
        explicit: pass ``confirm=True`` to proceed. Use ``save_project_as`` to
        write to a new path without overwriting the current file.
        """
        if not confirm:
            return {
                "ok": False,
                "error": (
                    "Saving overwrites the project file on disk. Call "
                    "save_project with confirm=true to proceed, or use "
                    "save_project_as to save to a new path."
                ),
            }
        ok = QgsProject.instance().write()
        return {"ok": bool(ok), "path": QgsProject.instance().fileName() or None}

    def save_project_as(self, path):
        """Save the project to a new ``path`` (.qgs or .qgz) without overwriting
        the current project file.
        """
        if not isinstance(path, str) or not path.strip():
            return {"ok": False, "error": "path must be a non-empty string"}
        path = path.strip()
        lowered = path.lower()
        if not (lowered.endswith(".qgs") or lowered.endswith(".qgz")):
            return {"ok": False, "error": "path must end with .qgs or .qgz"}
        try:
            ok = QgsProject.instance().write(path)
            if not ok:
                return {"ok": False, "error": "QgsProject.write() returned False"}
            log_event("toolkit.save_project_as", path=path)
            return {"ok": True, "path": path}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------ #
    # Print layout creation and export                                   #
    # ------------------------------------------------------------------ #
    def create_layout(self, title, layers=None, page_size="A4", orientation="portrait"):
        """Create a print layout in the current QGIS project.

        Sets up a default page (configurable size/orientation) and a map item
        showing ``layers`` (or all visible layers when ``layers`` is None) at
        the current canvas extent. Runs on the main thread; the dispatcher in
        ``core.tools.dispatch`` wraps this call in ``executor.run_sync``.
        """
        if not isinstance(title, str) or not title.strip():
            return {"ok": False, "error": "title must be a non-empty string"}
        title = title.strip()
        orientation = (orientation or "portrait").strip().lower()
        if orientation not in ("portrait", "landscape"):
            return {"ok": False, "error": "orientation must be 'portrait' or 'landscape'"}
        page_size = (page_size or "A4").strip()
        allowed_sizes = ("A4", "A3", "A2", "A1", "Letter", "Legal")
        if page_size not in allowed_sizes:
            return {"ok": False, "error": f"page_size must be one of {allowed_sizes}"}
        try:
            from qgis.core import (
                QgsLayoutItemMap,
                QgsLayoutItemPage,
                QgsPrintLayout,
                QgsProject,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"QGIS layout imports failed: {exc}"}
        try:
            project = QgsProject.instance()
            manager = project.layoutManager()
            for existing in manager.layouts():
                if existing.name() == title:
                    return {
                        "ok": False,
                        "error": (
                            f"Layout {title!r} already exists. Use a different name."
                        ),
                    }

            layout = QgsPrintLayout(project)
            layout.initializeDefaults()

            # Configure the page size and orientation on the first page.
            # Qt6/QGIS4 uses scoped Qgis.LayoutItemPageOrientation.Landscape/
            # Portrait; QGIS 3 uses the unscoped QgsLayoutItemPage constants.
            collection = layout.pageCollection()
            page_count = collection.pageCount()
            orient_attr = "Landscape" if orientation == "landscape" else "Portrait"
            orient_enum = None
            orient_cls = getattr(Qgis, "LayoutItemPageOrientation", None)
            if orient_cls is not None:
                orient_enum = getattr(orient_cls, orient_attr, None)
            if orient_enum is None:
                orient_enum = getattr(QgsLayoutItemPage, orient_attr, None)
            for i in range(page_count):
                collection.page(i).setPageSize(page_size, orient_enum)

            layout.setName(title)

            # Locate the map item created by initializeDefaults and configure it.
            map_item = None
            for item in layout.items():
                if isinstance(item, QgsLayoutItemMap):
                    map_item = item
                    break
            if map_item is not None:
                resolved = []
                if layers:
                    for ref in layers:
                        layer, lerr = self._resolve_layer_ref(ref)
                        if lerr is not None:
                            return lerr
                        resolved.append(layer)
                else:
                    # Fall back to all currently visible layers.
                    canvas = self.iface.mapCanvas() if self.iface is not None else None
                    if canvas is not None:
                        resolved = [lyr for lyr in canvas.layers() if lyr is not None]
                if resolved:
                    map_item.setLayers(resolved)
                canvas = self.iface.mapCanvas() if self.iface is not None else None
                if canvas is not None:
                    map_item.setExtent(canvas.extent())

            manager.addLayout(layout)
            self._canvas_dirty = True
            log_event(
                "toolkit.create_layout",
                title=title,
                page_size=page_size,
                orientation=orientation,
            )
            return {"ok": True, "layout_id": title, "name": title}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def export_layout(self, layout_id, output_path, format="pdf"):
        """Export a print layout to PDF or PNG.

        ``layout_id`` is the layout name; ``output_path`` must end with ``.pdf``
        or ``.png`` matching ``format``. Runs on the main thread; the dispatcher
        in ``core.tools.dispatch`` wraps this call in ``executor.run_sync``.
        """
        if not isinstance(layout_id, str) or not layout_id.strip():
            return {"ok": False, "error": "layout_id must be a non-empty string"}
        layout_id = layout_id.strip()
        if not isinstance(output_path, str) or not output_path.strip():
            return {"ok": False, "error": "output_path must be a non-empty string"}
        output_path = output_path.strip()
        fmt = (format or "pdf").strip().lower()
        if fmt not in ("pdf", "png"):
            return {"ok": False, "error": "format must be 'pdf' or 'png'"}
        expected_ext = ".pdf" if fmt == "pdf" else ".png"
        if not output_path.lower().endswith(expected_ext):
            return {
                "ok": False,
                "error": f"output_path must end with {expected_ext} for format {fmt!r}",
            }
        try:
            from qgis.core import QgsLayoutExporter, QgsProject
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"QGIS layout exports failed: {exc}"}
        try:
            project = QgsProject.instance()
            manager = project.layoutManager()
            target = None
            for layout in manager.layouts():
                if layout.name() == layout_id:
                    target = layout
                    break
            if target is None:
                return {"ok": False, "error": f"Layout {layout_id!r} not found."}

            exporter = QgsLayoutExporter(target)
            if fmt == "pdf":
                settings = QgsLayoutExporter.PdfExportSettings()
                result = exporter.exportToPdf(output_path, settings)
            else:
                settings = QgsLayoutExporter.ImageExportSettings()
                result = exporter.exportToImage(output_path, settings)

            # QgsLayoutExporter.Success == 0
            success = getattr(QgsLayoutExporter, "Success", 0)
            if result != success:
                return {
                    "ok": False,
                    "error": f"Export failed with code {result}",
                }
            log_event(
                "toolkit.export_layout",
                layout_id=layout_id,
                output_path=output_path,
                format=fmt,
            )
            return {"ok": True, "output_path": output_path, "format": fmt}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------ #
    # Symbology, selection, reprojection, raster, and field tools       #
    # ------------------------------------------------------------------ #
    def _resolve_layer_ref(self, layer_id):
        """Resolve a layer by project id, kept tool-layer id, or name.

        Returns ``(layer, error_dict)``; exactly one is non-None. Accepts a
        ``QgsMapLayer`` passthrough so callers can hand in a live layer too.
        """
        if isinstance(layer_id, QgsMapLayer):
            return layer_id, None
        if not isinstance(layer_id, str) or not layer_id.strip():
            return None, {"ok": False, "error": "layer_id must be a non-empty string"}
        ref = layer_id.strip()
        project = QgsProject.instance()
        layer = project.mapLayer(ref)
        if layer is not None:
            return layer, None
        registry = self._ensure_tool_layer_registry()
        if ref in registry:
            return registry[ref], None
        matches = project.mapLayersByName(ref)
        if matches:
            return matches[0], None
        return None, {"ok": False, "error": f"Layer not found: {layer_id!r}"}

    def set_layer_style(
        self,
        layer_id,
        style_type,
        field=None,
        color_ramp=None,
        color_ramp_name=None,
        classes=None,
        opacity=None,
        rules=None,
    ):
        """Apply symbology to a vector layer. Runs on the main thread."""
        try:
            from qgis.core import (
                QgsCategorizedSymbolRenderer,
                QgsFillSymbol,
                QgsGraduatedSymbolRenderer,
                QgsHeatmapRenderer,
                QgsLineSymbol,
                QgsMarkerSymbol,
                QgsRendererCategory,
                QgsRuleBasedRenderer,
                QgsSingleSymbolRenderer,
                QgsStyle,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"QGIS symbol imports failed: {exc}"}

        layer, err = self._resolve_layer_ref(layer_id)
        if err is not None:
            return err
        if not isinstance(layer, QgsVectorLayer):
            return {"ok": False, "error": f"Layer {layer.name()!r} is not a vector layer"}

        try:
            def _build_ramp():
                # Named QGIS ramp takes precedence over a hex list.
                if color_ramp_name:
                    try:
                        ramp = QgsStyle.instance().colorRamp(color_ramp_name)
                        if ramp is not None:
                            return ramp
                    except Exception:  # nosec B110
                        pass
                if color_ramp and isinstance(color_ramp, (list, tuple)) and len(color_ramp) >= 2:
                    try:
                        from qgis.core import QgsGradientColorRamp
                        from qgis.PyQt.QtGui import QColor
                        stops = [
                            (float(i) / (len(color_ramp) - 1), QColor(c))
                            for i, c in enumerate(color_ramp)
                        ]
                        return QgsGradientColorRamp(QColor(color_ramp[0]), QColor(color_ramp[-1]), stops[1:-1])
                    except Exception:  # nosec B110
                        pass
                # Fallback: random color ramp.
                try:
                    from qgis.core import QgsRandomColorRamp
                    return QgsRandomColorRamp()
                except Exception:  # nosec B110
                    return None

            def _default_symbol(geometry_type):
                if geometry_type == 0:  # Point
                    return QgsMarkerSymbol()
                if geometry_type == 1:  # Line
                    return QgsLineSymbol()
                return QgsFillSymbol()

            geom_type = layer.geometryType()
            renderer = None

            if style_type == "single":
                sym = _default_symbol(geom_type)
                renderer = QgsSingleSymbolRenderer(sym)

            elif style_type == "categorized":
                if not field:
                    return {"ok": False, "error": "categorized style requires a 'field'"}
                ramp = _build_ramp()
                categories = []
                idx = layer.fields().lookupField(field)
                if idx < 0:
                    return {"ok": False, "error": f"Field not found: {field!r}"}
                for feat in layer.getFeatures():
                    val = feat[field]
                    if val not in [c.value() for c in categories]:
                        sym = _default_symbol(geom_type)
                        if ramp is not None:
                            try:
                                sym.setColor(ramp.color(len(categories)))
                            except Exception:  # nosec B110
                                pass
                        categories.append(QgsRendererCategory(val, sym, str(val)))
                renderer = QgsCategorizedSymbolRenderer(field, categories)

            elif style_type == "graduated":
                if not field:
                    return {"ok": False, "error": "graduated style requires a 'field'"}
                ramp = _build_ramp()
                n_classes = int(classes) if classes else 5
                renderer = QgsGraduatedSymbolRenderer(field, [])
                try:
                    renderer.updateClasses(layer, n_classes)
                except Exception:  # nosec B110
                    pass
                try:
                    renderer.setClassAttribute(field)
                except Exception:  # nosec B110
                    pass
                if ramp is not None:
                    try:
                        renderer.updateColorRamp(ramp)
                    except Exception:  # nosec B110
                        pass

            elif style_type == "rule_based":
                if not rules or not isinstance(rules, (list, tuple)):
                    return {"ok": False, "error": "rule_based style requires a 'rules' list"}
                root_sym = _default_symbol(geom_type)
                root_rule = QgsRuleBasedRenderer.Rule(root_sym)
                for rule in rules:
                    label = rule.get("label", "")
                    expr = rule.get("expression", "")
                    color = rule.get("color")
                    sym = _default_symbol(geom_type)
                    if color:
                        try:
                            from qgis.PyQt.QtGui import QColor
                            sym.setColor(QColor(color))
                        except Exception:  # nosec B110
                            pass
                    child = QgsRuleBasedRenderer.Rule(sym, label=label, filterExpression=expr)
                    root_rule.appendChild(child)
                renderer = QgsRuleBasedRenderer(root_rule)

            elif style_type == "heatmap":
                if not field:
                    return {"ok": False, "error": "heatmap style requires a 'field'"}
                renderer = QgsHeatmapRenderer()
                try:
                    renderer.setWeightExpression(field)
                except Exception:  # nosec B110
                    pass

            else:
                return {"ok": False, "error": f"Unknown style_type: {style_type!r}"}

            if renderer is None:
                return {"ok": False, "error": "Failed to build a renderer"}
            layer.setRenderer(renderer)
            if opacity is not None:
                try:
                    layer.setOpacity(float(opacity) / 100.0)
                except Exception:  # nosec B110
                    pass
            layer.triggerRepaint()
            self._canvas_dirty = True
            log_event("toolkit.set_layer_style", layer=layer.name(), style_type=style_type)
            return {"ok": True, "layer_id": layer.id(), "style_type": style_type}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def select_by_attribute(self, layer_id, field, op, value=None):
        """Select features in a layer by attribute value comparison."""
        layer, err = self._resolve_layer_ref(layer_id)
        if err is not None:
            return err
        if not isinstance(layer, QgsVectorLayer):
            return {"ok": False, "error": f"Layer {layer.name()!r} is not a vector layer"}
        try:
            ops = {
                "eq": "=",
                "ne": "<>",
                "lt": "<",
                "le": "<=",
                "gt": ">",
                "ge": ">=",
                "like": "LIKE",
                "isnull": "IS NULL",
            }
            if op not in ops:
                return {"ok": False, "error": f"Unsupported operator: {op!r}"}
            if op == "isnull":
                expr = f'"{field}" IS NULL'
            elif value is None:
                return {"ok": False, "error": f"value required for op {op!r}"}
            elif isinstance(value, str):
                escaped = value.replace("'", "''")
                expr = f'"{field}" {ops[op]} \'{escaped}\''
            elif isinstance(value, bool):
                expr = f'"{field}" {ops[op]} {str(value).lower()}'
            else:
                expr = f'"{field}" {ops[op]} {value}'
            layer.selectByExpression(expr)
            log_event("toolkit.select_by_attribute", layer=layer.name(), op=op, field=field)
            return {"ok": True, "selected_count": layer.selectedFeatureCount()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def select_by_expression(self, layer_id, expression):
        """Select features in a layer using a QGIS expression string."""
        layer, err = self._resolve_layer_ref(layer_id)
        if err is not None:
            return err
        if not isinstance(layer, QgsVectorLayer):
            return {"ok": False, "error": f"Layer {layer.name()!r} is not a vector layer"}
        try:
            layer.selectByExpression(expression)
            log_event("toolkit.select_by_expression", layer=layer.name())
            return {"ok": True, "selected_count": layer.selectedFeatureCount()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def select_within(self, layer_id, overlay_layer_id):
        """Select features in layer_id that are within features of overlay_layer_id."""
        layer, err = self._resolve_layer_ref(layer_id)
        if err is not None:
            return err
        overlay, oerr = self._resolve_layer_ref(overlay_layer_id)
        if oerr is not None:
            return oerr
        if not isinstance(layer, QgsVectorLayer):
            return {"ok": False, "error": f"Layer {layer.name()!r} is not a vector layer"}
        if not isinstance(overlay, QgsVectorLayer):
            return {"ok": False, "error": f"Overlay layer {overlay.name()!r} is not a vector layer"}
        try:
            import processing
            processing.run(
                "native:selectbylocation",
                {
                    "INPUT": layer,
                    "INTERSECT": overlay,
                    "PREDICATE": [0],  # 0 = intersect (within covers this)
                    "METHOD": 1,  # 1 = create new selection
                },
            )
            log_event("toolkit.select_within", layer=layer.name(), overlay=overlay.name())
            return {"ok": True, "selected_count": layer.selectedFeatureCount()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def clear_selection(self, layer_id):
        """Clear the current selection in a layer."""
        layer, err = self._resolve_layer_ref(layer_id)
        if err is not None:
            return err
        if not isinstance(layer, QgsVectorLayer):
            return {"ok": False, "error": f"Layer {layer.name()!r} is not a vector layer"}
        try:
            layer.removeSelection()
            log_event("toolkit.clear_selection", layer=layer.name())
            return {"ok": True, "selected_count": 0}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def invert_selection(self, layer_id):
        """Invert the current selection in a layer."""
        layer, err = self._resolve_layer_ref(layer_id)
        if err is not None:
            return err
        if not isinstance(layer, QgsVectorLayer):
            return {"ok": False, "error": f"Layer {layer.name()!r} is not a vector layer"}
        try:
            selected = set(layer.selectedFeatureIds())
            inverted = [f.id() for f in layer.getFeatures() if f.id() not in selected]
            layer.selectByIds(inverted)
            log_event("toolkit.invert_selection", layer=layer.name())
            return {"ok": True, "selected_count": layer.selectedFeatureCount()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def reproject_layer(self, layer_id, target_crs):
        """Reproject a layer to a target CRS and add the result as a new layer."""
        layer, err = self._resolve_layer_ref(layer_id)
        if err is not None:
            return err
        try:
            import processing
            from qgis.core import QgsCoordinateReferenceSystem
            crs = QgsCoordinateReferenceSystem(target_crs)
            if not crs.isValid():
                return {"ok": False, "error": f"Invalid target CRS: {target_crs!r}"}
            output = processing.run(
                "native:reprojectlayer",
                {
                    "INPUT": layer,
                    "TARGET_CRS": crs,
                    "OPERATION": "",
                    "OUTPUT": "TEMPORARY_OUTPUT",
                },
            )
            result_layer = output.get("OUTPUT") if isinstance(output, dict) else None
            if result_layer is None:
                return {"ok": False, "error": "reprojectlayer produced no output"}
            new_id = self._register_tool_layer(result_layer)
            self._canvas_dirty = True
            log_event("toolkit.reproject_layer", layer=layer.name(), target_crs=target_crs)
            return {"ok": True, "layer_id": new_id, "name": result_layer.name()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def set_project_crs(self, crs):
        """Set the CRS of the current QGIS project."""
        try:
            from qgis.core import QgsCoordinateReferenceSystem
            ref = QgsCoordinateReferenceSystem(crs)
            if not ref.isValid():
                return {"ok": False, "error": f"Invalid CRS: {crs!r}"}
            QgsProject.instance().setCrs(ref)
            self._canvas_dirty = True
            log_event("toolkit.set_project_crs", crs=crs)
            return {"ok": True, "crs": crs}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def analyze_raster(self, layer_id, band=1):
        """Get band statistics for a raster layer (min, max, mean, ...)."""
        layer, err = self._resolve_layer_ref(layer_id)
        if err is not None:
            return err
        if not isinstance(layer, QgsRasterLayer):
            return {"ok": False, "error": f"Layer {layer.name()!r} is not a raster layer"}
        try:
            band = int(band)
            if band < 1:
                return {"ok": False, "error": "band must be >= 1"}
            stats = layer.dataProvider().bandStatistics(band)
            log_event("toolkit.analyze_raster", layer=layer.name(), band=band)
            return {
                "ok": True,
                "band": band,
                "min": stats.minimumValue,
                "max": stats.maximumValue,
                "mean": stats.mean,
                "std_dev": stats.stdDev,
                "sum": stats.sum,
                "range": stats.range,
                "count": stats.elementCount,
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def get_algorithm_parameters(self, algorithm_id):
        """Return parameter definitions for a QGIS processing algorithm."""
        try:
            alg = QgsApplication.processingRegistry().algorithmById(algorithm_id)
            if alg is None:
                return {"ok": False, "error": f"Algorithm not found: {algorithm_id!r}"}
            params = []
            for param in alg.parameterDefinitions():
                params.append({
                    "name": param.name(),
                    "type": param.type(),
                    "description": param.description(),
                    "required": not (param.flags() & _param_flag_optional()),
                    "default": param.defaultValue(),
                    "is_destination": param.isDestination(),
                })
            log_event("toolkit.get_algorithm_parameters", algorithm_id=algorithm_id, count=len(params))
            return {"ok": True, "parameters": params}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def field_calculator(
        self,
        layer_id,
        field_name,
        expression,
        field_type="double",
        field_length=80,
        field_precision=0,
        virtual=False,
    ):
        """Add a calculated field to a vector layer.

        For ``virtual=True`` a virtual field is added in-place on the main
        thread; otherwise the native fieldcalculator processing algorithm
        produces a new layer that is registered for chaining.
        """
        layer, err = self._resolve_layer_ref(layer_id)
        if err is not None:
            return err
        if not isinstance(layer, QgsVectorLayer):
            return {"ok": False, "error": f"Layer {layer.name()!r} is not a vector layer"}
        try:
            # Map field_type string to the native:fieldcalculator FIELD_TYPE enum.
            type_map = {"double": 6, "integer": 0, "string": 2, "date": 7}
            type_int = type_map.get(field_type, 6)
            if virtual:
                from qgis.core import QgsExpression, QgsField
                from qgis.PyQt.QtCore import QVariant
                variant_type_map = {
                    "double": QVariant.Double,
                    "integer": QVariant.Int,
                    "string": QVariant.String,
                    "date": QVariant.Date,
                }
                fld = QgsField(
                    field_name,
                    variant_type_map.get(field_type, QVariant.Double),
                    "",
                    int(field_length),
                    int(field_precision),
                )
                idx = layer.addExpressionField(QgsExpression(expression), fld)
                if idx < 0:
                    return {"ok": False, "error": "addExpressionField failed"}
                layer.triggerRepaint()
                self._canvas_dirty = True
                log_event("toolkit.field_calculator", layer=layer.name(), field=field_name, virtual=True)
                return {"ok": True, "layer_id": layer.id(), "field_name": field_name}
            import processing
            output = processing.run(
                "native:fieldcalculator",
                {
                    "INPUT": layer,
                    "FIELD_NAME": field_name,
                    "FIELD_TYPE": type_int,
                    "FIELD_LENGTH": int(field_length),
                    "FIELD_PRECISION": int(field_precision),
                    "FORMULA": expression,
                    "OUTPUT": "TEMPORARY_OUTPUT",
                },
            )
            result_layer = output.get("OUTPUT") if isinstance(output, dict) else None
            if result_layer is None:
                return {"ok": False, "error": "fieldcalculator produced no output"}
            new_id = self._register_tool_layer(result_layer)
            self._canvas_dirty = True
            log_event("toolkit.field_calculator", layer=layer.name(), field=field_name, virtual=False)
            return {"ok": True, "layer_id": new_id, "field_name": field_name}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def _save_fetch_to_file(self, resp, url, head, content_type, status, start, task=None):
        """Stream a binary web_fetch response to a temp file.

        Returns the standard web_fetch result shape with ``file_path``
        instead of ``body`` so the archive/raster lands on disk without
        flooding the chat history with undecodable bytes. ``task`` (the
        wrapping QgsTask, when present) gets live progress and provides
        user cancellation.
        """
        name = safe_filename_from_url(url)
        download_dir = tempfile.mkdtemp(prefix="agenticgis_fetch_")
        file_path = os.path.join(download_dir, name)
        try:
            total_bytes = int(resp.headers.get("Content-Length") or 0) or None
        except (TypeError, ValueError):
            total_bytes = None
        size = 0
        try:
            with open(file_path, "wb") as fh:
                size, cancelled = stream_response_to_file(
                    resp, fh, head,
                    chunk_size=_WEB_FETCH_CHUNK_BYTES,
                    max_bytes=_WEB_FETCH_MAX_DOWNLOAD_BYTES,
                    task=task,
                    total_bytes=total_bytes,
                )
        except BaseException as exc:  # noqa: BLE001
            try:
                os.remove(file_path)
            except OSError:
                pass
            try:
                os.rmdir(download_dir)
            except OSError:
                pass
            log_event(
                "toolkit.web_fetch.error",
                url=url[:200],
                status=status,
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                error=str(exc),
            )
            return {"ok": False, "error": f"binary download failed: {exc}", "status": status}
        if cancelled:
            try:
                os.remove(file_path)
            except OSError:
                pass
            try:
                os.rmdir(download_dir)
            except OSError:
                pass
            log_event(
                "toolkit.web_fetch.end",
                url=url[:200],
                status=status,
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                binary=True,
                cancelled=True,
            )
            return {"ok": False, "error": "cancelled by user", "cancelled": True}
        log_event(
            "toolkit.web_fetch.end",
            url=url[:200],
            status=status,
            elapsed_ms=int((time.perf_counter() - start) * 1000),
            binary=True,
            size_bytes=size,
        )
        return {
            "ok": True,
            "status": status,
            "url": url,
            "content_type": content_type,
            "binary": True,
            "file_path": file_path,
            "size_bytes": size,
            "description": f"Downloaded {name} ({size} bytes)",
            "hint": (
                "Binary file saved to disk (not inlined in chat). Use the "
                "file_path directly: add_layer(uri=file_path) for rasters/"
                "vectors, run_pyqgis with zipfile to extract archives, or "
                "'/vsizip/<file_path>/<inner_file>' as a layer uri to read "
                "from inside a ZIP without extracting."
            ),
        }

    def web_fetch(self, url, max_length=500000, verify_ssl=True, task=None):
        """Fetch a public URL via HTTP GET using the stdlib (urllib).

        Requires external access permission via the existing guardrail.
        Text responses return status, content-type, and the body (with
        JSON parsed when the response claims to be JSON). Binary responses
        are streamed to a temp file and return ``file_path`` instead of a
        body. ``task`` is the wrapping QgsTask (when dispatched as a
        background task) — used for download progress and cancellation;
        it is internal plumbing, not an agent-facing parameter.

        Set ``verify_ssl=False`` for servers with incomplete/self-signed
        certificate chains."""
        if not isinstance(url, str) or not url.strip():
            return {"ok": False, "error": "url must be a non-empty string"}
        if not url.lower().startswith(("http://", "https://")):
            return {"ok": False, "error": "Only http:// and https:// URLs are supported"}
        try:
            max_length = int(max_length)
        except (TypeError, ValueError):
            max_length = 500000
        max_length = max(1, min(max_length, 1_000_000))
        verify_ssl = False if verify_ssl is False else True

        import urllib.request
        import json as _json
        import ssl

        start = time.perf_counter()
        req = urllib.request.Request(url, method="GET")
        ssl_context = ssl._create_unverified_context() if not verify_ssl else None  # nosec B413,B323
        try:
            with _safe_urlopen(req, timeout=30, context=ssl_context) as resp:  # nosec B310
                status = resp.getcode()
                headers = dict(resp.headers)
                content_type = headers.get("Content-Type", "")
                # Peek at the head first: binary payloads (ZIP, GeoTIFF,
                # images, ...) must never be inlined into chat history —
                # they bloat every later LLM request. Stream them to a
                # temp file and return the path instead.
                head = resp.read(_WEB_FETCH_SNIFF_BYTES)
                if is_binary_content(content_type, head):
                    return self._save_fetch_to_file(
                        resp, url, head, content_type, status, start, task=task
                    )
                remaining = max(0, max_length + 1 - len(head))
                body = head + (resp.read(remaining) if remaining else b"")
                truncated = len(body) > max_length
                if truncated:
                    body = body[:max_length]
                try:
                    text = body.decode("utf-8")
                except UnicodeDecodeError:
                    try:
                        text = body.decode("latin-1")
                    except UnicodeDecodeError:
                        text = body.decode("utf-8", errors="replace")
                result = {
                    "ok": True,
                    "status": status,
                    "url": url,
                    "content_type": content_type,
                    "length": len(body),
                    "truncated": truncated,
                    "body": text,
                }
                if "json" in content_type.lower():
                    try:
                        result["json"] = _json.loads(text)
                    except ValueError:
                        pass
                log_event(
                    "toolkit.web_fetch.end",
                    url=url[:200],
                    status=status,
                    elapsed_ms=int((time.perf_counter() - start) * 1000),
                    truncated=truncated,
                )
                return result
        except urllib.error.HTTPError as exc:
            log_event(
                "toolkit.web_fetch.error",
                url=url[:200],
                status=exc.code,
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                error=exc.reason,
            )
            return {"ok": False, "error": f"HTTP {exc.code}: {exc.reason}", "status": exc.code}
        except urllib.error.URLError as exc:
            reason = str(exc.reason)
            hint = ""
            if verify_ssl and ("SSL" in reason or "CERTIFICATE" in reason or "VERIFY" in reason):
                hint = " (Hint: set verify_ssl=false if the server has an incomplete certificate chain.)"
            log_event(
                "toolkit.web_fetch.error",
                url=url[:200],
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                error=reason,
            )
            return {"ok": False, "error": f"URL error: {reason}{hint}"}
        except Exception as exc:  # noqa: BLE001
            log_event(
                "toolkit.web_fetch.error",
                url=url[:200],
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def create_chart(self, layer_id=None, field_name=None, chart_type="bar", colors=None,
                     label_field=None, value_field=None, aggregate=None,
                     data=None, title=None):
        """Generate chart data from a vector layer field, or from
        agent-supplied ``data`` ([{label, value}, ...] with optional
        ``title``) when the numbers are already computed.

        Returns structured data for the chat dock to render as a chart.

        Optional ``colors`` is a list of hex strings applied to the
        data points in display order. The chart widget cycles the
        list if it has fewer entries than data points, and falls back
        to its default A-to-B gradient when None or empty.

        Optional ``label_field`` supplies readable display labels for
        grouped/code values without changing the grouping field.

        Optional ``value_field`` + ``aggregate`` plot a numeric measure
        instead of category counts: ``field_name`` is the category/label
        axis and the numeric ``value_field`` is reduced per category
        ("sum" by default, also "mean"/"max"/"min"). With no value_field
        the chart counts feature occurrences per category.
        """
        # Validate colors up front so the user gets a clear error
        # rather than a silent fallback. We accept both '#rrggbb' and
        # '#RGB' forms; case-insensitive.
        clean_colors, color_error = _clean_chart_colors(colors)
        if color_error:
            return {"ok": False, "error": color_error}
        if data is not None:
            return _chart_from_data(data, chart_type, clean_colors, title)
        if chart_type in _DATA_ONLY_CHARTS:
            return {"ok": False, "error": _DATA_ONLY_ERROR.format(chart_type)}
        if not layer_id or not field_name:
            return {"ok": False, "error": "provide either data, or layer_id + field_name"}
        agg, agg_error = _resolve_chart_aggregate(aggregate, value_field)
        if agg_error:
            return {"ok": False, "error": agg_error}
        layer = QgsProject.instance().mapLayer(layer_id)
        if layer is None:
            return {"ok": False, "error": f"No layer with id {layer_id!r}"}
        if not isinstance(layer, QgsVectorLayer):
            return {"ok": False, "error": "Layer is not a vector layer"}

        field_idx = layer.fields().indexFromName(field_name)
        if field_idx == -1:
            return {"ok": False, "error": f"Field {field_name!r} not found"}
        label_idx = -1
        attr_names = [field_name]
        if label_field:
            label_idx = layer.fields().indexFromName(label_field)
            if label_idx != -1 and label_field != field_name:
                attr_names.append(label_field)
        value_idx = -1
        if value_field:
            value_idx = layer.fields().indexFromName(value_field)
            if value_idx == -1:
                return {"ok": False, "error": f"Field {value_field!r} not found"}
            if value_field not in attr_names:
                attr_names.append(value_field)

        # pull only the needed fields, no geometry — cuts allocation for big layers.
        from qgis.core import QgsFeatureRequest
        req = QgsFeatureRequest().setFlags(_no_geometry_flag())
        req.setSubsetOfAttributes(attr_names, layer.fields())
        with self._cancel.scope() as (event, owner):
            groups = {}
            display_labels = {}
            feature_iter = layer.getFeatures(req)
            scanned = 0
            for i, feature in enumerate(feature_iter):
                if owner and event is not None and event.is_set():
                    return {"ok": False, "error": "cancelled by user", "cancelled": True}
                if i >= DEFAULT_FEATURE_SCAN_LIMIT:
                    break
                attrs = feature.attributes()
                val = attrs[field_idx] if field_idx < len(attrs) else None
                num = None
                if value_idx != -1:
                    num = _coerce_number(
                        attrs[value_idx] if value_idx < len(attrs) else None
                    )
                if val not in groups:
                    groups[val] = _new_chart_acc()
                _update_chart_acc(groups[val], num)
                if label_idx != -1 and val not in display_labels:
                    display = attrs[label_idx] if label_idx < len(attrs) else None
                    if not _is_blank_chart_label(display):
                        display_labels[val] = display
                scanned = i + 1
                # Yield to the event loop every 100 features to prevent UI freeze.
                # processEvents() is only safe on the main thread; when this
                # scan runs inside a QgsTask worker the guard skips it.
                if i % EVENT_PUMP_INTERVAL == 0:
                    _pump_events()

        result = {
            "ok": True,
            "chart_type": chart_type,
            "title": _chart_title(field_name, layer.name(), value_field, agg),
            "data": _finalize_chart_data(groups, display_labels, agg),
            "field": field_name,
            "layer_name": layer.name(),
            "aggregate": agg,
            "scanned_features": scanned,
            "truncated": scanned >= DEFAULT_FEATURE_SCAN_LIMIT,
            "total_rows": len(groups),  # categories before the top-20 cut
        }
        if value_field:
            result["value_field"] = value_field
        if label_idx != -1:
            result["label_field"] = label_field
        if clean_colors:
            result["colors"] = clean_colors
        return result

    def get_layer_statistics(self, layer_id, field_name=None):
        """Calculate statistics for a vector layer or specific field."""
        layer = QgsProject.instance().mapLayer(layer_id)
        if layer is None:
            return {"ok": False, "error": f"No layer with id {layer_id!r}"}
        if not isinstance(layer, QgsVectorLayer):
            return {"ok": False, "error": "Layer is not a vector layer"}

        stats = {
            "layer_name": layer.name(),
            "total_features": layer.featureCount(),
            "valid": layer.isValid(),
            "crs": layer.crs().authid() if layer.crs().isValid() else None,
            # int: on PyQt6 the enum would be stored in the session as "GeometryType.Polygon"
            "geometry_type": int(getattr(layer.geometryType(), "value", layer.geometryType())),
        }

        if field_name:
            field_idx = layer.fields().indexFromName(field_name)
            if field_idx == -1:
                return {"ok": False, "error": f"Field {field_name!r} not found"}

            # only the requested attribute, no geometry; stream values so
            # large layers don't get materialised into Python lists.
            from qgis.core import QgsFeatureRequest
            req = QgsFeatureRequest().setFlags(_no_geometry_flag())
            req.setSubsetOfAttributes([field_name], layer.fields())
            event, owner = self._cancel.register()
            try:
                scanned = 0
                distinct_values = set()
                null_count = 0
                numeric_count = 0
                numeric_min = None
                numeric_max = None
                numeric_sum = 0.0
                numeric_sum_sq = 0.0
                for i, feature in enumerate(layer.getFeatures(req)):
                    if owner and event is not None and event.is_set():
                        return {"ok": False, "error": "cancelled by user", "cancelled": True}
                    if i >= DEFAULT_FEATURE_SCAN_LIMIT:
                        break
                    attrs = feature.attributes()
                    val = attrs[field_idx] if field_idx < len(attrs) else None
                    scanned = i + 1
                    distinct_values.add(val)
                    if val is None:
                        null_count += 1
                    if val is not None:
                        try:
                            num = float(val)
                        except (TypeError, ValueError):
                            num = None
                        if num is not None:
                            numeric_count += 1
                            numeric_sum += num
                            numeric_sum_sq += num * num
                            numeric_min = num if numeric_min is None else min(numeric_min, num)
                            numeric_max = num if numeric_max is None else max(numeric_max, num)
                    # Yield to the event loop every 100 features to prevent UI freeze.
                    # processEvents() is only safe on the main thread; when this
                    # scan runs inside a QgsTask worker the guard skips it.
                    if i % EVENT_PUMP_INTERVAL == 0:
                        _pump_events()
            finally:
                if owner:
                    self._cancel.release(event)

            stats["field"] = field_name
            stats["distinct_count"] = len(distinct_values)
            stats["null_count"] = null_count
            stats["scanned_features"] = scanned
            stats["truncated"] = scanned >= DEFAULT_FEATURE_SCAN_LIMIT

            if numeric_count:
                stats["min"] = numeric_min
                stats["max"] = numeric_max
                stats["mean"] = numeric_sum / numeric_count
                stats["sum"] = numeric_sum
                stats["count"] = numeric_count
                if numeric_count > 1:
                    variance = (numeric_sum_sq - ((numeric_sum * numeric_sum) / numeric_count)) / (numeric_count - 1)
                    stats["stdev"] = max(variance, 0.0) ** 0.5
                else:
                    stats["stdev"] = 0.0

        return {"ok": True, "statistics": stats}
