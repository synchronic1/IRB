"""Hashing utilities for convergence detection."""

from __future__ import annotations

import hashlib


def blake3_hash(data: bytes) -> str:
    """Compute a BLAKE3 hex digest of data."""
    try:
        import blake3
        return blake3.blake3(data).hexdigest()
    except ImportError:
        # Fallback to blake2b if blake3 extension is unavailable
        return hashlib.blake2b(data, digest_size=32).hexdigest()
