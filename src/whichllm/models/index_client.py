"""Download and cache the prebuilt whichllm index.

One conditional GET replaces the Hub list calls, the curated model lookups
and the benchmark scrapes of a live fetch. The file is revalidated with its
ETag every few hours; when the network is down a cached index of any age is
used, and without one callers fall back to a live fetch.

``WHICHLLM_INDEX_URL`` points the client at another index; ``off`` disables
it, so every cache miss fetches live as before.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from whichllm.models.index_format import DEFAULT_INDEX_URL, decode_index
from whichllm.models.serialization import dicts_to_models
from whichllm.models.types import ModelInfo
from whichllm.utils import _cache_dir

logger = logging.getLogger(__name__)

CACHE_DIR = _cache_dir()
INDEX_CACHE_FILE = CACHE_DIR / "index.json.gz"
INDEX_STATE_FILE = CACHE_DIR / "index-state.json"
REVALIDATE_SECONDS = 6 * 3600
_TIMEOUT_SECONDS = 15.0
_DISABLED = {"", "0", "off", "false", "none"}


@dataclass
class IndexCatalog:
    models: list[ModelInfo]
    benchmark_scores: dict[str, float]
    built_at: str
    # True when the network was unreachable and a cached copy was used.
    offline: bool = False

    @property
    def age_seconds(self) -> float | None:
        try:
            built = datetime.strptime(self.built_at, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None
        return time.time() - built.replace(tzinfo=timezone.utc).timestamp()


def index_url() -> str | None:
    """Index location; ``WHICHLLM_INDEX_URL=off`` disables the index."""
    value = os.environ.get("WHICHLLM_INDEX_URL")
    if value is None:
        return DEFAULT_INDEX_URL
    return None if value.strip().lower() in _DISABLED else value.strip()


def _read_state() -> dict:
    try:
        state = json.loads(INDEX_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _read_cached(url: str, state: dict) -> dict | None:
    if state.get("url") != url:
        return None
    try:
        return decode_index(INDEX_CACHE_FILE.read_bytes())
    except (OSError, ValueError) as e:
        logger.debug(f"Cached index unusable: {e}")
        return None


def _save(raw: bytes | None, url: str, etag: str | None) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        if raw is not None:
            INDEX_CACHE_FILE.write_bytes(raw)
        state = {"url": url, "etag": etag, "checked_at": time.time()}
        INDEX_STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    except OSError as e:
        logger.debug(f"Could not cache the index: {e}")


def _fetch(url: str, etag: str | None) -> httpx.Response:
    headers = {"If-None-Match": etag} if etag else {}
    return httpx.get(
        url, headers=headers, timeout=_TIMEOUT_SECONDS, follow_redirects=True
    )


def _catalog(payload: dict | None, offline: bool = False) -> IndexCatalog | None:
    if payload is None:
        return None
    try:
        models = dicts_to_models(payload["models"])
    except (KeyError, TypeError, ValueError) as e:
        logger.warning(f"Index models unreadable ({e}); not using the index")
        return None
    return IndexCatalog(
        models=models,
        benchmark_scores=dict(payload["benchmark_scores"]),
        built_at=payload["built_at"],
        offline=offline,
    )


def load_index() -> IndexCatalog | None:
    """The current index, a cached copy if offline, or None to fetch live.

    Never raises for network or file problems: any of them means None, and
    the caller does exactly what it did before the index existed.
    """
    url = index_url()
    if url is None:
        return None
    state = _read_state()
    cached = _read_cached(url, state)
    fresh = time.time() - state.get("checked_at", 0) < REVALIDATE_SECONDS
    if cached is not None and fresh:
        return _catalog(cached)

    try:
        resp = _fetch(url, state.get("etag") if cached is not None else None)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        logger.debug(f"Index fetch failed: {e}")
        return _catalog(cached, offline=True)

    if resp.status_code == 304 and cached is not None:
        _save(None, url, state.get("etag"))
        return _catalog(cached)
    if resp.status_code == 200:
        try:
            payload = decode_index(resp.content)
        except ValueError as e:
            logger.warning(f"Downloaded index is invalid ({e}); not using it")
        else:
            catalog = _catalog(payload)
            if catalog is not None:
                _save(resp.content, url, resp.headers.get("ETag"))
                return catalog
    else:
        logger.debug(f"Index fetch returned HTTP {resp.status_code}")
    return _catalog(cached, offline=True)
