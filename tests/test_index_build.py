"""Index build quality gates and the build script's previous-index handling."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import whichllm.models.index_build as build_mod
from whichllm.models.hf import _FRONTIER_MODEL_IDS, ModelFetchReport
from whichllm.models.index_format import INDEX_SCHEMA_VERSION, encode_index
from whichllm.models.types import ModelInfo

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_index.py"


def _models(count: int) -> list[dict]:
    ids = list(_FRONTIER_MODEL_IDS) + [
        f"org/Model-{i}" for i in range(count - len(_FRONTIER_MODEL_IDS))
    ]
    return [
        {"id": i, "name": i, "parameter_count": 1, "gguf_variants": []} for i in ids
    ]


def _payload(models: int = 1400, scores: int = 4700) -> dict:
    return {
        "schema_version": INDEX_SCHEMA_VERSION,
        "built_at": "2026-11-14T03:00:00Z",
        "builder": {"whichllm_version": "test", "git_commit": "test"},
        "stats": {},
        "models": _models(models),
        "benchmark_scores": {f"org/s-{i}": 50.0 for i in range(scores)},
    }


def test_healthy_build_passes_without_previous():
    assert build_mod.quality_problems(_payload(), ModelFetchReport(), None) == []


def test_healthy_build_passes_against_similar_previous():
    previous = _payload(models=1450, scores=4800)
    assert build_mod.quality_problems(_payload(), ModelFetchReport(), previous) == []


def test_small_build_fails_minimums():
    problems = build_mod.quality_problems(
        _payload(models=200, scores=100), ModelFetchReport(), None
    )
    assert any("models" in p and "minimum" in p for p in problems)
    assert any("benchmark ids" in p for p in problems)


def test_drop_from_previous_fails():
    previous = _payload(models=3000, scores=9000)
    problems = build_mod.quality_problems(_payload(), ModelFetchReport(), previous)
    assert any("models dropped" in p for p in problems)
    assert any("benchmark_scores dropped" in p for p in problems)


def test_failed_catalog_requests_fail():
    report = ModelFetchReport(failed=["models?limit=300"])
    problems = build_mod.quality_problems(_payload(), report, None)
    assert any("catalog requests failed" in p for p in problems)


def _without_frontier() -> dict:
    payload = _payload()
    payload["models"] = [
        {"id": f"org/Other-{i}", "name": "x", "parameter_count": 1} for i in range(1400)
    ]
    return payload


def test_missing_frontier_models_fail():
    problems = build_mod.quality_problems(_without_frontier(), ModelFetchReport(), None)
    assert any("curated recent models" in p for p in problems)


def test_unavailable_frontier_models_are_not_expected():
    report = ModelFetchReport(unavailable=list(_FRONTIER_MODEL_IDS))
    assert build_mod.quality_problems(_without_frontier(), report, None) == []


def test_broken_structure_short_circuits():
    assert build_mod.quality_problems({"models": []}, ModelFetchReport(), None)


def test_build_index_reuses_previous_dates_and_skips_known(monkeypatch):
    models = [
        ModelInfo(id="a/A-7B", family_id="a", name="A-7B", parameter_count=7),
        ModelInfo(id="b/B-7B", family_id="b", name="B-7B", parameter_count=7),
    ]
    asked: list[list[str]] = []

    async def fake_fetch_models(include_vision, report):
        assert include_vision is True
        return models

    async def fake_scores():
        return {"a/A-7B": 70.0}

    async def fake_dates(ids):
        asked.append(list(ids))
        return {i: "2026-09-09T00:00:00.000Z" for i in ids}

    monkeypatch.setattr(build_mod, "fetch_models", fake_fetch_models)
    monkeypatch.setattr(build_mod, "fetch_benchmark_scores", fake_scores)
    monkeypatch.setattr(build_mod, "fetch_model_published_at", fake_dates)
    previous = {"models": [{"id": "a/A-7B", "published_at": "2026-01-01"}]}

    payload, report = asyncio.run(build_mod.build_index(previous=previous))

    assert asked == [["b/B-7B"]]
    dates = {m["id"]: m["published_at"] for m in payload["models"]}
    assert dates == {"a/A-7B": "2026-01-01", "b/B-7B": "2026-09-09T00:00:00.000Z"}
    # Stored ungrouped, exactly as a live fetch caches them.
    assert {m["family_id"] for m in payload["models"]} == {"a", "b"}
    assert payload["benchmark_scores"] == {"a/A-7B": 70.0}
    assert payload["stats"]["models"] == 2


def _script():
    spec = importlib.util.spec_from_file_location("build_index_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_missing_previous_file_is_skipped(tmp_path):
    assert _script().load_previous(str(tmp_path / "nope.json.gz")) is None


def test_invalid_previous_file_is_skipped(tmp_path):
    bad = tmp_path / "index.json.gz"
    bad.write_bytes(b"not an index")
    assert _script().load_previous(str(bad)) is None


def test_valid_previous_file_is_read(tmp_path):
    good = tmp_path / "index.json.gz"
    payload = _payload(models=100, scores=1)
    good.write_bytes(encode_index(payload))
    assert _script().load_previous(str(good)) == payload


def test_failed_gate_writes_nothing(monkeypatch, tmp_path):
    script = _script()

    async def tiny_build(**_kwargs):
        payload = _payload(models=10, scores=10)
        payload["stats"] = {
            "models": 10,
            "families": 10,
            "benchmarks": 10,
            "published_dates": 0,
            "published_date_lookups": 0,
            "gguf_repos": 0,
        }
        return payload, ModelFetchReport()

    monkeypatch.setattr(script, "build_index", tiny_build)
    out = tmp_path / "site"
    assert script.main(["--out", str(out)]) == 1
    assert not out.exists()
    assert script.main(["--out", str(out), "--force"]) == 0
    assert (out / "index.json.gz").exists()
    assert (out / "index-meta.json").exists()
