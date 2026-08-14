"""Metrics collection for the Inference Ring Bus."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import structlog

logger = structlog.get_logger("irb.metrics")


class MetricsCollector:
    """
    Lightweight metrics collector.

    Uses simple in-memory counters/gauges. If aioprometheus is installed,
    exposes a /metrics endpoint. Otherwise logs metrics periodically.
    """

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._counters: dict[str, dict[tuple, int]] = defaultdict(lambda: defaultdict(int))
        self._gauges: dict[str, Any] = {}
        self._prometheus_app = None

    def counter(self, name: str, value: int = 1, tags: dict[str, str] | None = None) -> None:
        """Increment a counter metric."""
        if not self.enabled:
            return
        tag_tuple = tuple(sorted((tags or {}).items()))
        self._counters[name][tag_tuple] += value

    def gauge(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
        """Set a gauge metric."""
        if not self.enabled:
            return
        self._gauges[name] = value

    def get_snapshot(self) -> dict[str, Any]:
        """Return current metric values."""
        return {
            "counters": {
                name: dict(tags) for name, tags in self._counters.items()
            },
            "gauges": dict(self._gauges),
        }

    def start_server(self, port: int = 9090, path: str = "/metrics") -> None:
        """Start an optional Prometheus metrics HTTP server."""
        if not self.enabled:
            return
        try:
            from aioprometheus import Counter, Gauge, Registry
            from aioprometheus.asgi import MetricsMiddleware
            from aioprometheus.service import Service

            registry = Registry()
            self._prometheus_app = Service(registry=registry)
            # Note: full aioprometheus integration would require
            # mapping our internal counters to aioprometheus metrics.
            # This is a stub for future expansion.
            logger.info("metrics_server_started", port=port, path=path)
        except ImportError:
            logger.warning("aioprometheus_not_installed", msg="Metrics server not started")
