"""Index client: download, cache, fallback, and wiring into the commands."""

from __future__ import annotations

import time

import httpx
import pytest
from typer.testing import CliRunner

import whichllm.models.index_client as client
from whichllm.cli import app
from whichllm.hardware.types import GPUInfo, HardwareInfo
from whichllm.models.index_format import encode_index

from tests.test_index_format import payload

URL = "https://example.test/index/v1/index.json.gz"


@pytest.fixture
def index_env(monkeypatch, tmp_path):
    monkeypatch.setenv("WHICHLLM_INDEX_URL", URL)
    monkeypatch.setattr(client, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(client, "INDEX_CACHE_FILE", tmp_path / "index.json.gz")
    monkeypatch.setattr(client, "INDEX_STATE_FILE", tmp_path / "index-state.json")
    calls: list[dict] = []

    def serve(response):
        def fake_fetch(url, etag):
            calls.append({"url": url, "etag": etag})
            if isinstance(response, Exception):
                raise response
            return response

        monkeypatch.setattr(client, "_fetch", fake_fetch)

    return serve, calls


def _response(status: int, content: bytes = b"", etag: str | None = None):
    headers = {"ETag": etag} if etag else {}
    return httpx.Response(status, content=content, headers=headers)


def test_disabled_by_env(monkeypatch):
    monkeypatch.setenv("WHICHLLM_INDEX_URL", "off")
    assert client.index_url() is None
    assert client.load_index() is None


def test_default_url_when_unset(monkeypatch):
    monkeypatch.delenv("WHICHLLM_INDEX_URL")
    assert client.index_url() == client.DEFAULT_INDEX_URL
    assert "holl4ndtv.github.io/what-llm-can-you-choose" in client.DEFAULT_INDEX_URL


def test_downloads_and_caches(index_env):
    serve, calls = index_env
    serve(_response(200, encode_index(payload()), etag='"v1"'))
    catalog = client.load_index()
    assert catalog is not None
    assert [m.id for m in catalog.models] == ["org/Model-7B"]
    assert catalog.benchmark_scores == {"org/Model-7B": 61.5}
    assert client.INDEX_CACHE_FILE.exists()

    # Fresh cached copy: no second request.
    assert client.load_index() is not None
    assert len(calls) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.ConnectError("offline"),
        _response(404),
        _response(500),
        _response(200, b"<html>not an index</html>"),
        _response(200, encode_index({"schema_version": 1})),
    ],
)
def test_no_cache_and_bad_fetch_means_live(index_env, response):
    serve, _calls = index_env
    serve(response)
    assert client.load_index() is None
    assert not client.INDEX_CACHE_FILE.exists()


def test_stale_cache_revalidates_with_etag(index_env):
    serve, calls = index_env
    serve(_response(200, encode_index(payload()), etag='"v1"'))
    client.load_index()
    client._save(None, URL, '"v1"')
    state = client._read_state()
    state["checked_at"] = time.time() - client.REVALIDATE_SECONDS - 1
    client.INDEX_STATE_FILE.write_text(__import__("json").dumps(state))

    serve(_response(304))
    catalog = client.load_index()
    assert catalog is not None and not catalog.offline
    assert calls[-1]["etag"] == '"v1"'


def test_offline_with_stale_cache_uses_it(index_env):
    serve, _calls = index_env
    serve(_response(200, encode_index(payload())))
    client.load_index()
    client.INDEX_STATE_FILE.write_text(
        __import__("json").dumps({"url": URL, "checked_at": 0})
    )
    serve(httpx.ConnectError("offline"))
    catalog = client.load_index()
    assert catalog is not None and catalog.offline


def test_cache_for_another_url_is_ignored(index_env, monkeypatch):
    serve, _calls = index_env
    serve(_response(200, encode_index(payload())))
    client.load_index()
    monkeypatch.setenv("WHICHLLM_INDEX_URL", "https://other.test/index.json.gz")
    serve(_response(404))
    assert client.load_index() is None


def _hw() -> HardwareInfo:
    return HardwareInfo(
        gpus=[
            GPUInfo(
                name="GPU",
                vendor="nvidia",
                vram_bytes=24 * 1024**3,
                memory_bandwidth_gbps=900.0,
            )
        ],
        cpu_name="CPU",
        cpu_cores=8,
        ram_bytes=64 * 1024**3,
        disk_free_bytes=500 * 1024**3,
        os="linux",
    )


@pytest.fixture
def recommend_env(monkeypatch, index_env):
    serve, calls = index_env
    captured: dict = {}

    def fake_rank_models(models, hardware, **kwargs):
        captured["models"] = [m.id for m in models]
        captured["scores"] = kwargs.get("benchmark_scores")
        return []

    def no_live_fetch(*_args, **_kwargs):
        raise AssertionError("live fetch must not run")

    monkeypatch.setattr("whichllm.hardware.detector.detect_hardware", _hw)
    monkeypatch.setattr("whichllm.models.cache.load_cache", lambda **_kw: None)
    monkeypatch.setattr("whichllm.models.cache.save_cache", lambda *a, **k: None)
    monkeypatch.setattr("whichllm.engine.ranker.rank_models", fake_rank_models)
    monkeypatch.setattr("whichllm.output.display.display_hardware", lambda hw: None)
    monkeypatch.setattr(
        "whichllm.output.display.display_ranking", lambda results, **kw: None
    )
    return serve, calls, captured, no_live_fetch


def test_recommend_reads_index_on_cache_miss(monkeypatch, recommend_env):
    serve, _calls, captured, no_live_fetch = recommend_env
    serve(_response(200, encode_index(payload())))
    monkeypatch.delenv("WHICHLLM_ALL_SOURCES")
    monkeypatch.setattr("whichllm.models.fetcher.fetch_models", no_live_fetch)
    monkeypatch.setattr(
        "whichllm.models.benchmark.fetch_benchmark_scores", no_live_fetch
    )

    result = CliRunner().invoke(app, [])

    assert result.exit_code == 0, result.output
    assert captured["models"] == ["org/Model-7B"]
    # Product default ranks on Hugging Face data only, index or not.
    assert captured["scores"] == {}


def test_recommend_all_sources_uses_index_scores(monkeypatch, recommend_env):
    serve, _calls, captured, no_live_fetch = recommend_env
    serve(_response(200, encode_index(payload())))
    monkeypatch.setattr("whichllm.models.fetcher.fetch_models", no_live_fetch)
    monkeypatch.setattr(
        "whichllm.models.benchmark.fetch_benchmark_scores", no_live_fetch
    )
    monkeypatch.setattr("whichllm.models.benchmark.load_benchmark_cache", lambda: None)

    result = CliRunner().invoke(app, ["--all-sources"])

    assert result.exit_code == 0, result.output
    assert captured["scores"] == {"org/Model-7B": 61.5}


def test_recommend_falls_back_to_live_when_index_404(monkeypatch, recommend_env):
    serve, calls, captured, _no_live = recommend_env
    serve(_response(404))
    from whichllm.models.types import ModelInfo

    async def live_fetch(include_vision, report):
        return [
            ModelInfo(id="live/Model-8B", family_id="x", name="x", parameter_count=8)
        ]

    monkeypatch.setattr("whichllm.models.fetcher.fetch_models", live_fetch)

    result = CliRunner().invoke(app, [])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert captured["models"] == ["live/Model-8B"]


def test_refresh_skips_index(monkeypatch, recommend_env):
    serve, calls, captured, _no_live = recommend_env
    serve(_response(200, encode_index(payload())))
    from whichllm.models.types import ModelInfo

    async def live_fetch(include_vision, report):
        return [
            ModelInfo(id="live/Model-8B", family_id="x", name="x", parameter_count=8)
        ]

    monkeypatch.setattr("whichllm.models.fetcher.fetch_models", live_fetch)

    result = CliRunner().invoke(app, ["--refresh"])

    assert result.exit_code == 0, result.output
    assert calls == []
    assert captured["models"] == ["live/Model-8B"]


def test_load_models_helper_uses_index(monkeypatch, index_env):
    serve, _calls = index_env
    serve(_response(200, encode_index(payload())))
    monkeypatch.setattr("whichllm.models.cache.load_cache", lambda **_kw: None)
    from whichllm.cli_models import _load_models

    assert [m.id for m in _load_models(refresh=False)] == ["org/Model-7B"]
