"""Hosting several rings in one runtime.

A ring is a RingBus plus the asyncio task running its loop. The manager owns
their lifecycle and persists the definitions of rings created at runtime, so a
ring stays reusable across restarts until it is decommissioned.

The ring loaded from irb.yaml is registered as `default` and is not persisted
here — that file remains its source of truth.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import structlog

from .config import BusConfig, RingConfig
from .core import RingBus
from .factory import StationBuildError, build_station

logger = structlog.get_logger("irb.manager")

DEFAULT_RING_ID = "default"
_ID_SAFE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class RingPersistenceError(RuntimeError):
    """Ring definitions could not be written to the state file.

    Raised rather than swallowed so a create or decommission fails loudly
    instead of leaving disk and memory disagreeing about which rings exist.
    """


class RingManager:
    """Creates, tracks, and decommissions rings."""

    def __init__(self, state_path: str | Path = "data/rings.json") -> None:
        self._rings: dict[str, RingBus] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._state_path = Path(state_path)
        self._shutdown_requested = False

    # ------------------------------------------------------------------
    # Access
    # ------------------------------------------------------------------
    def get(self, ring_id: str) -> RingBus:
        ring = self._rings.get(ring_id)
        if ring is None:
            raise LookupError(f"unknown ring '{ring_id}'")
        return ring

    def exists(self, ring_id: str) -> bool:
        return ring_id in self._rings

    def list_rings(self) -> list[dict[str, Any]]:
        """Summary of every ring, for the dashboard's cards."""
        summaries = []
        for ring_id, ring in self._rings.items():
            status = ring.status()
            summaries.append({
                "ring_id": ring_id,
                "name": ring.name,
                "running": ring.running,
                "is_default": ring_id == DEFAULT_RING_ID,
                "created_at": ring.created_at,
                "uptime_seconds": status["uptime_seconds"],
                "station_count": len(ring.ring_order),
                "ring_order": ring.ring_order,
                "station_types": [
                    (ring.config.stations.get(n) or {}).get("type", "unknown")
                    for n in ring.ring_order
                ],
                "queue_depth": status["queue_depth"],
                "in_flight": status["in_flight"],
                "total_tasks_ever": status["total_tasks_ever"],
                "tasks_by_status": status["tasks_by_status"],
            })
        return sorted(summaries, key=lambda r: (not r["is_default"], r["created_at"]))

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def register(self, ring: RingBus, start: bool = True) -> RingBus:
        """Adopt an already-built ring (used for the one from irb.yaml)."""
        self._rings[ring.ring_id] = ring
        if self._shutdown_requested:
            ring.running = False
            ring._shutdown_event.set()
        if start:
            self._tasks[ring.ring_id] = asyncio.create_task(
                ring.run(), name=f"ring:{ring.ring_id}"
            )
            await asyncio.sleep(0)  # let the loop reach its first await
        return ring

    async def create(
        self,
        name: str,
        stations: dict[str, dict[str, Any]],
        ring_order: list[str],
        bus: dict[str, Any] | None = None,
        ring_id: str | None = None,
        persist: bool = True,
    ) -> RingBus:
        """Build and start a new ring. Raises StationBuildError on a bad spec."""
        ring_id = ring_id or self._slug(name)
        if not isinstance(ring_id, str) or not _ID_SAFE.match(ring_id):
            raise StationBuildError(
                "ring id must be lowercase alphanumeric, with underscores or hyphens"
            )
        if ring_id == DEFAULT_RING_ID:
            raise StationBuildError("ring id 'default' is reserved for irb.yaml")
        if ring_id in self._rings:
            raise StationBuildError(f"ring '{ring_id}' already exists")
        if not isinstance(ring_order, list) or any(
            not isinstance(station_name, str) or not station_name
            for station_name in ring_order
        ):
            raise StationBuildError("ring_order must contain station names")
        if len(ring_order) < 2:
            raise StationBuildError("a ring needs at least two stations")
        if len(set(ring_order)) != len(ring_order):
            raise StationBuildError("ring_order must contain unique station names")
        missing = [s for s in ring_order if s not in stations]
        if missing:
            raise StationBuildError(f"ring_order names unknown stations: {', '.join(missing)}")

        config = RingConfig(
            bus=BusConfig(**(bus or {})),
            ring_topology=list(ring_order),
            stations=dict(stations),
        )
        ring = RingBus(config, ring_id=ring_id, name=name)

        # Build every station before starting, so a bad spec fails the whole
        # create rather than leaving a half-assembled ring running.
        built = [build_station(n, stations[n]) for n in ring_order]
        for station in built:
            ring.register_station(station)

        await self.register(ring, start=True)
        if persist:
            try:
                self._save()
            except RingPersistenceError:
                await self._discard(ring_id)
                raise
        logger.info("ring_created", ring=ring_id, name=name, stations=len(ring_order))
        return ring

    async def decommission(self, ring_id: str) -> None:
        """Stop a ring and forget it. The default ring cannot be removed."""
        if ring_id == DEFAULT_RING_ID:
            raise ValueError("the default ring is defined by irb.yaml and cannot be decommissioned")
        self.get(ring_id)

        # Persist the desired state before stopping the live ring. If the
        # state path is unavailable, the API reports failure and the ring
        # remains running and visible.
        remaining = {rid: value for rid, value in self._rings.items() if rid != ring_id}
        self._save(remaining)
        await self._discard(ring_id)
        logger.info("ring_decommissioned", ring=ring_id)

    async def shutdown(self) -> None:
        """Stop every ring — used when the process is going down."""
        for ring_id in list(self._rings):
            await self._discard(ring_id)

    def request_shutdown(self) -> None:
        """Request all live rings to stop without per-ring signal handlers."""
        self._shutdown_requested = True
        for ring in self._rings.values():
            ring.running = False
            ring._shutdown_event.set()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    async def _discard(self, ring_id: str) -> None:
        """Stop and forget a ring that could not be made durable.

        Used to roll back a create whose state write failed, so the caller
        never ends up with a ring that is running but would vanish on restart.
        """
        ring = self._rings.pop(ring_id, None)
        if ring is None:
            return
        ring.running = False
        ring._shutdown_event.set()
        task = self._tasks.pop(ring_id, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await ring.checkpoint_manager.close()
        logger.warning("ring_discarded", ring=ring_id)

    def _definition(self, ring: RingBus) -> dict[str, Any]:
        return {
            "ring_id": ring.ring_id,
            "name": ring.name,
            "ring_order": list(ring.ring_order),
            "stations": {n: dict(ring.config.stations.get(n) or {}) for n in ring.ring_order},
            "bus": ring.config.bus.model_dump(),
        }

    def _save(self, rings: dict[str, RingBus] | None = None) -> None:
        """Write ring definitions so they come back after a restart.

        Takes the set to persist so a caller can write the state it intends
        to end up in — decommission saves the remainder before stopping the
        live ring, and reports failure rather than losing it silently.
        """
        source = self._rings if rings is None else rings
        payload = [
            self._definition(r) for rid, r in source.items() if rid != DEFAULT_RING_ID
        ]
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self._state_path)
        except (OSError, TypeError, ValueError) as exc:
            logger.error("ring_state_save_failed", error=str(exc))
            raise RingPersistenceError(
                f"could not write ring state to {self._state_path}: {exc}"
            ) from exc

    async def restore(self) -> int:
        """Recreate persisted rings. Returns how many came back."""
        if not self._state_path.is_file():
            return 0
        try:
            definitions = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("ring_state_load_failed", error=str(exc))
            return 0

        restored = 0
        for definition in definitions if isinstance(definitions, list) else []:
            try:
                await self.create(
                    name=definition.get("name") or definition["ring_id"],
                    stations=definition["stations"],
                    ring_order=definition["ring_order"],
                    bus=definition.get("bus"),
                    ring_id=definition["ring_id"],
                    persist=False,
                )
                restored += 1
            except Exception as exc:
                # One unbuildable ring must not stop the others from returning.
                logger.error(
                    "ring_restore_failed",
                    ring=definition.get("ring_id"),
                    error=str(exc),
                )
        if restored:
            logger.info("rings_restored", count=restored)
        return restored

    def save(self) -> None:
        """Persist current definitions (after a station is added or removed)."""
        self._save()

    @staticmethod
    def _slug(name: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        return slug or f"ring-{int(time.time())}"
