"""Zero-dependency thread-safe Prometheus-format metrics registry."""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping

_UUID_SEGMENT = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_HEX_SEGMENT = re.compile(r"^[0-9a-fA-F]{8,}$")
_ID_PREFIX_SEGMENT = re.compile(r"^[a-zA-Z]+[-_][0-9a-zA-Z_-]*\d[0-9a-zA-Z_-]*$")

DEFAULT_HISTOGRAM_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

LabelsKey = tuple[tuple[str, str], ...]


def _is_dynamic_segment(seg: str) -> bool:
    return bool(
        seg.isdigit()
        or _UUID_SEGMENT.match(seg)
        or _HEX_SEGMENT.match(seg)
        or _ID_PREFIX_SEGMENT.match(seg)
    )


def normalize_metric_path(path: str) -> str:
    """Collapse dynamic ID path segments into ':id' to bound Prometheus cardinality."""
    if not path or path == "/":
        return "/"
    parts = [seg for seg in path.split("/") if seg]
    normalized = [":id" if _is_dynamic_segment(seg) else seg for seg in parts]
    return "/" + "/".join(normalized)


def _freeze_labels(labels: Mapping[str, str] | None) -> LabelsKey:
    if not labels:
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in labels.items()))


def _escape_label_value(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_labels(labels: LabelsKey, extra: tuple[str, str] | None = None) -> str:
    items = list(labels)
    if extra is not None:
        items.append(extra)
    if not items:
        return ""
    joined = ",".join(f'{k}="{_escape_label_value(v)}"' for k, v in items)
    return "{" + joined + "}"


class MetricsRegistry:
    """Thread-safe in-process Prometheus metrics collector (counters, gauges, histograms)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, dict[LabelsKey, float]] = {}
        self._gauges: dict[str, dict[LabelsKey, float]] = {}
        self._histograms: dict[
            str, dict[LabelsKey, tuple[tuple[float, ...], list[int], float, int]]
        ] = {}

    def inc_counter(
        self,
        name: str,
        labels: Mapping[str, str] | None = None,
        amount: float = 1.0,
    ) -> None:
        """Increment a named counter metric."""
        key = _freeze_labels(labels)
        with self._lock:
            series = self._counters.setdefault(name, {})
            series[key] = series.get(key, 0.0) + amount

    def inc_gauge(
        self,
        name: str,
        labels: Mapping[str, str] | None = None,
        amount: float = 1.0,
    ) -> None:
        """Increment a named gauge metric."""
        key = _freeze_labels(labels)
        with self._lock:
            series = self._gauges.setdefault(name, {})
            series[key] = series.get(key, 0.0) + amount

    def dec_gauge(
        self,
        name: str,
        labels: Mapping[str, str] | None = None,
        amount: float = 1.0,
    ) -> None:
        """Decrement a named gauge metric."""
        self.inc_gauge(name, labels=labels, amount=-amount)

    def observe_histogram(
        self,
        name: str,
        value: float,
        labels: Mapping[str, str] | None = None,
        buckets: tuple[float, ...] = DEFAULT_HISTOGRAM_BUCKETS,
    ) -> None:
        """Record an observation into a cumulative Prometheus histogram."""
        key = _freeze_labels(labels)
        sorted_buckets = tuple(sorted(buckets))
        with self._lock:
            series = self._histograms.setdefault(name, {})
            entry = series.get(key)
            if entry is None:
                counts = [0] * len(sorted_buckets)
                total_sum = 0.0
                total_count = 0
            else:
                sorted_buckets, counts, total_sum, total_count = entry

            for idx, upper in enumerate(sorted_buckets):
                if value <= upper:
                    counts[idx] += 1
            series[key] = (sorted_buckets, counts, total_sum + value, total_count + 1)

    def _render_scalar_metrics(
        self,
        lines: list[str],
        store: dict[str, dict[LabelsKey, float]],
        metric_type: str,
    ) -> None:
        for name in sorted(store):
            lines.append(f"# TYPE {name} {metric_type}")
            series = store[name]
            for labels in sorted(series):
                lines.append(f"{name}{_format_labels(labels)} {series[labels]}")

    def _render_histograms(self, lines: list[str]) -> None:
        for name in sorted(self._histograms):
            lines.append(f"# TYPE {name} histogram")
            series = self._histograms[name]
            for labels in sorted(series):
                buckets, counts, total_sum, total_count = series[labels]
                for upper, bucket_count in zip(buckets, counts, strict=True):
                    lbl = _format_labels(labels, ("le", str(upper)))
                    lines.append(f"{name}_bucket{lbl} {bucket_count}")
                inf_lbl = _format_labels(labels, ("le", "+Inf"))
                lines.append(f"{name}_bucket{inf_lbl} {total_count}")
                base_lbl = _format_labels(labels)
                lines.append(f"{name}_sum{base_lbl} {total_sum}")
                lines.append(f"{name}_count{base_lbl} {total_count}")

    def render_prometheus(self) -> str:
        """Render all registered metrics in Prometheus text exposition format."""
        lines: list[str] = []
        with self._lock:
            self._render_scalar_metrics(lines, self._counters, "counter")
            self._render_scalar_metrics(lines, self._gauges, "gauge")
            self._render_histograms(lines)
        return "\n".join(lines) + ("\n" if lines else "")
