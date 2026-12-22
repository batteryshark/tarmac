"""Read-only provider adapters. Each exposes `source` and `fetch(now) -> Snapshot`.

Adapters never write or refresh credentials. A failure becomes a snapshot with
status "unknown" and a short reason, never a zero.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.client import HTTPException

from .. import state
from ..models import ProviderError, Snapshot, unknown
from . import antigravity, claude, codex, deepseek, spend
from ._io import MALFORMED_DATA


def registered_adapters() -> dict:
    adapters = (claude, codex, codex.extra_account(), antigravity, spend.openai_api, spend.anthropic_api, deepseek)
    return {adapter.source: adapter for adapter in adapters if adapter is not None}


ADAPTERS = registered_adapters()
SOURCES = tuple(ADAPTERS)


def visible(name: str) -> bool:
    """Hide disconnected accounts in current views, without pruning shared state."""
    return not name.startswith("codex:") or name in ADAPTERS


def saved_snapshots() -> dict[str, Snapshot]:
    return {key: snap for key, snap in state.load_snapshots().items() if visible(key)}


def active_prefs(now: datetime, *, include_pending: bool = False) -> list[dict]:
    prefs = state.active_prefs(now, prune=False, include_pending=include_pending)
    return [p for p in prefs if visible(p["source"])]


def default_sources() -> tuple[str, ...]:
    """Explicit refresh can diagnose missing configuration; bulk refresh skips it."""
    if deepseek.key_file():
        return SOURCES
    return tuple(name for name in SOURCES if name != deepseek.source)


def refresh(sources: tuple[str, ...], now: datetime) -> list[Snapshot]:
    with ThreadPoolExecutor(len(ADAPTERS)) as pool:
        snapshots = list(pool.map(lambda name: read_source(name, now), sources))
    for snapshot in snapshots:
        snapshot.refreshed_at = now.isoformat()
    return snapshots


def read_source(name: str, now: datetime) -> Snapshot:
    adapter = ADAPTERS[name]
    try:
        snapshot = adapter.fetch(now)
        # The cache merges by source. Never let one adapter replace another's reading.
        if not isinstance(snapshot, Snapshot) or snapshot.source != name:
            return unknown(name, "unexpected provider result", now)
        return snapshot
    except ProviderError as err:
        return unknown(name, str(err), now)
    except (OSError, HTTPException) as err:
        return unknown(name, f"offline: {type(err).__name__}", now)
    except MALFORMED_DATA as err:
        # Conversion exceptions can contain the actual response or a credential.
        return unknown(name, f"unexpected shape: {type(err).__name__}", now)
