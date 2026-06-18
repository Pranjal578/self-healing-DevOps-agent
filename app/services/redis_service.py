"""
app/services/redis_service.py

Incident store abstraction with Redis backend and in-memory fallback.

When REDIS_URL is set in .env, incidents survive server restarts and are
shared across replicas.  When REDIS_URL is absent the original in-memory
dict behaviour is preserved — no Redis installation required for local dev.

Usage:
    from app.services.redis_service import get_incident_store
    store = get_incident_store()
    store.set(alert_id, {"status": "running", "state": {...}})
    inc = store.get(alert_id)
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional, Union

logger = logging.getLogger(__name__)

_REDIS_URL: str = os.getenv("REDIS_URL", "")
_KEY_PREFIX = "sha:incident:"   # sha = self-healing-agent
_INDEX_KEY = "sha:incident_ids"


# ── Redis Client (lazy, optional) ─────────────────────────────────────────────


_redis_client = None  # type: ignore[var-annotated]


def _get_redis():
    """Return a connected redis.Redis client, or None if unavailable."""
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    if not _REDIS_URL:
        return None
    try:
        import redis  # noqa: PLC0415

        client = redis.from_url(
            _REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        client.ping()
        _redis_client = client
        logger.info("[redis] Connected to Redis at %s.", _REDIS_URL.split("@")[-1])
        return _redis_client
    except ImportError:
        logger.warning("[redis] redis-py not installed — using in-memory store.")
        return None
    except Exception as exc:
        logger.warning("[redis] Redis unavailable (%s) — using in-memory store.", exc)
        return None


def is_redis_available() -> bool:
    """Return True if a live Redis connection exists."""
    return _get_redis() is not None


# ── Store Implementations ─────────────────────────────────────────────────────


class MemoryIncidentStore:
    """
    In-process dict-backed store.
    Incidents are lost on server restart.  Fine for local development.
    """

    def __init__(self) -> None:
        self._data: dict[str, dict] = {}

    # ── Core interface ────────────────────────────────────────────────────

    def set(self, alert_id: str, incident: dict) -> None:
        """Insert or fully replace an incident."""
        self._data[alert_id] = incident

    def get(self, alert_id: str) -> Optional[dict]:
        """Return the incident dict, or None if not found."""
        return self._data.get(alert_id)

    def update_status(self, alert_id: str, status: str) -> None:
        """Update only the top-level 'status' field."""
        if alert_id in self._data:
            self._data[alert_id]["status"] = status

    def all(self) -> dict[str, dict]:
        """Return a snapshot of all incidents keyed by alert_id."""
        return dict(self._data)

    # ── Python protocol helpers ───────────────────────────────────────────

    def __contains__(self, alert_id: str) -> bool:
        return alert_id in self._data

    def __len__(self) -> int:
        return len(self._data)

    @property
    def backend(self) -> str:
        return "memory"


class RedisIncidentStore:
    """
    Redis-backed store.
    Incidents survive server restarts and are visible to all replicas.
    Each incident is stored as a JSON string under a dedicated key.
    A Redis Set tracks all alert IDs for listing.
    """

    def __init__(self, client: Any) -> None:
        self._r = client

    def _key(self, alert_id: str) -> str:
        return f"{_KEY_PREFIX}{alert_id}"

    # ── Core interface ────────────────────────────────────────────────────

    def set(self, alert_id: str, incident: dict) -> None:
        """Insert or fully replace an incident in Redis."""
        self._r.set(self._key(alert_id), json.dumps(incident, default=str))
        self._r.sadd(_INDEX_KEY, alert_id)

    def get(self, alert_id: str) -> Optional[dict]:
        """Return the incident dict, or None if not found."""
        raw = self._r.get(self._key(alert_id))
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            logger.error("[redis] Failed to deserialise incident %s.", alert_id)
            return None

    def update_status(self, alert_id: str, status: str) -> None:
        """Update only the top-level 'status' field (read-modify-write)."""
        incident = self.get(alert_id)
        if incident is not None:
            incident["status"] = status
            self.set(alert_id, incident)

    def all(self) -> dict[str, dict]:
        """Return all incidents as a dict keyed by alert_id."""
        ids: set[str] = self._r.smembers(_INDEX_KEY)
        result: dict[str, dict] = {}
        for aid in ids:
            inc = self.get(aid)
            if inc is not None:
                result[aid] = inc
        return result

    # ── Python protocol helpers ───────────────────────────────────────────

    def __contains__(self, alert_id: str) -> bool:
        return bool(self._r.exists(self._key(alert_id)))

    def __len__(self) -> int:
        return int(self._r.scard(_INDEX_KEY))

    @property
    def backend(self) -> str:
        return "redis"


IncidentStore = Union[MemoryIncidentStore, RedisIncidentStore]


# ── Factory ───────────────────────────────────────────────────────────────────


_store: Optional[IncidentStore] = None  # type: ignore[assignment]


def get_incident_store() -> IncidentStore:
    """
    Return the singleton incident store.

    Selection order:
      1. Redis (if REDIS_URL is set and reachable)
      2. In-memory dict (silent fallback — no config required)
    """
    global _store
    if _store is not None:
        return _store

    client = _get_redis()
    if client is not None:
        _store = RedisIncidentStore(client)
        logger.info("[redis] Incident store: Redis (persistent).")
    else:
        _store = MemoryIncidentStore()
        logger.info("[redis] Incident store: in-memory (non-persistent).")
    return _store
