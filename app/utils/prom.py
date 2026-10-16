"""
Minimal Prometheus text-format registry, local to this repository.

``prometheus_client`` is not a dependency of Mirza services, so this module
renders the exposition format (version 0.0.4) for the few counters, gauges and
histograms the task dashboard needs. Each service keeps its own copy of this
file (same convention as ``utils/tracing.py``); keep the copies identical.

Cardinality guard: every label declares the values it may take. Any other
value is exported as ``other``, so an ID, user, chat, URL or message text
passed by mistake can never become a time series.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Iterable, Mapping, Sequence

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
OTHER = "other"
DEFAULT_BUCKETS: tuple[float, ...] = (
    0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120, 300, 600, 1800, 3600, 14400,
)  # fmt: skip

_Key = tuple[str, ...]


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt(value: float) -> str:
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return repr(float(value)) if value != int(value) else str(int(value))


class _Metric:
    kind = ""

    def __init__(
        self, name: str, doc: str, labels: Mapping[str, Iterable[str]]
    ) -> None:
        self.name = name
        self.doc = doc
        self.label_names = tuple(labels)
        self._allowed = {k: frozenset(v) for k, v in labels.items()}
        self._lock = threading.Lock()

    def _key(self, values: Mapping[str, str]) -> _Key:
        if set(values) != set(self.label_names):
            raise ValueError(f"{self.name}: labels must be {self.label_names}")
        return tuple(
            v if (v := str(values[k])) in self._allowed[k] else OTHER
            for k in self.label_names
        )

    def _labels(self, key: _Key, extra: str = "") -> str:
        pairs = [f'{n}="{_escape(v)}"' for n, v in zip(self.label_names, key)]
        if extra:
            pairs.append(extra)
        return "{" + ",".join(pairs) + "}" if pairs else ""

    def _samples(self) -> list[str]:
        raise NotImplementedError

    def render(self) -> list[str]:
        return [
            f"# HELP {self.name} {self.doc}",
            f"# TYPE {self.name} {self.kind}",
            *self._samples(),
        ]

    def clear(self) -> None:
        raise NotImplementedError


class Counter(_Metric):
    kind = "counter"

    def __init__(self, name: str, doc: str, labels: Mapping[str, Iterable[str]]):
        super().__init__(name, doc, labels)
        self._values: dict[_Key, float] = {}

    def inc(self, amount: float = 1, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0) + amount

    def value(self, **labels: str) -> float:
        with self._lock:
            return self._values.get(self._key(labels), 0)

    def _samples(self) -> list[str]:
        with self._lock:
            return [
                f"{self.name}{self._labels(k)} {_fmt(v)}"
                for k, v in sorted(self._values.items())
            ]

    def clear(self) -> None:
        with self._lock:
            self._values.clear()


class Gauge(Counter):
    kind = "gauge"

    def set(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = value


class Histogram(_Metric):
    kind = "histogram"

    def __init__(
        self,
        name: str,
        doc: str,
        labels: Mapping[str, Iterable[str]],
        buckets: Sequence[float] = DEFAULT_BUCKETS,
    ) -> None:
        super().__init__(name, doc, labels)
        self.buckets = tuple(sorted(buckets))
        self._data: dict[_Key, list[float]] = {}  # per-bucket counts, sum, count

    def observe(self, seconds: float, **labels: str) -> None:
        if not math.isfinite(seconds):
            return
        seconds = max(0.0, seconds)
        key = self._key(labels)
        with self._lock:
            row = self._data.setdefault(key, [0.0] * (len(self.buckets) + 2))
            for i, bound in enumerate(self.buckets):
                if seconds <= bound:
                    row[i] += 1
            row[-2] += seconds
            row[-1] += 1

    def count(self, **labels: str) -> float:
        with self._lock:
            row = self._data.get(self._key(labels))
            return row[-1] if row else 0

    def total(self, **labels: str) -> float:
        """Return the sum of observed values for one label set."""
        with self._lock:
            row = self._data.get(self._key(labels))
            return row[-2] if row else 0

    def _samples(self) -> list[str]:
        out: list[str] = []
        with self._lock:
            for key, row in sorted(self._data.items()):
                for bound, n in zip(self.buckets, row):
                    out.append(
                        f"{self.name}_bucket{self._labels(key, f'le=\"{_fmt(bound)}\"')}"
                        f" {_fmt(n)}"
                    )
                out.append(
                    f"{self.name}_bucket{self._labels(key, 'le=\"+Inf\"')} {_fmt(row[-1])}"
                )
                out.append(f"{self.name}_sum{self._labels(key)} {_fmt(row[-2])}")
                out.append(f"{self.name}_count{self._labels(key)} {_fmt(row[-1])}")
        return out

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class Registry:
    """Ordered collection of metrics that renders one scrape response."""

    def __init__(self) -> None:
        self._metrics: list[_Metric] = []

    def register[M: _Metric](self, metric: M) -> M:
        if any(m.name == metric.name for m in self._metrics):
            raise ValueError(f"duplicate metric {metric.name}")
        self._metrics.append(metric)
        return metric

    def render(self) -> str:
        lines: list[str] = []
        for metric in self._metrics:
            lines.extend(metric.render())
        return "\n".join(lines) + "\n"

    def clear(self) -> None:
        for metric in self._metrics:
            metric.clear()


REGISTRY = Registry()
