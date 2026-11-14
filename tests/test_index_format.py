"""Index file encoding and shape checks."""

from __future__ import annotations

import gzip

import pytest

from whichllm.models.index_format import (
    INDEX_SCHEMA_VERSION,
    decode_index,
    encode_index,
    structure_problems,
)
from whichllm.models.serialization import dicts_to_models, models_to_dicts
from whichllm.models.types import GGUFVariant, ModelInfo


def _model(model_id: str = "org/Model-7B") -> ModelInfo:
    return ModelInfo(
        id=model_id,
        family_id=model_id.lower(),
        name=model_id.split("/")[-1],
        parameter_count=7_000_000_000,
        downloads=100,
        likes=5,
        published_at="2026-10-01T00:00:00.000Z",
        gguf_variants=[
            GGUFVariant(
                filename="model-Q4_K_M.gguf",
                quant_type="Q4_K_M",
                file_size_bytes=4_000_000_000,
            )
        ],
    )


def payload(models=None, scores=None) -> dict:
    return {
        "schema_version": INDEX_SCHEMA_VERSION,
        "built_at": "2026-11-14T03:00:00Z",
        "builder": {"whichllm_version": "test", "git_commit": "test"},
        "stats": {},
        "models": models_to_dicts(models or [_model()]),
        "benchmark_scores": scores if scores is not None else {"org/Model-7B": 61.5},
    }


def test_round_trip_keeps_models_and_scores():
    original = payload()
    decoded = decode_index(encode_index(original))
    assert decoded == original
    models = dicts_to_models(decoded["models"])
    assert models[0].id == "org/Model-7B"
    assert models[0].gguf_variants[0].quant_type == "Q4_K_M"
    assert decoded["benchmark_scores"] == {"org/Model-7B": 61.5}


def test_encoding_is_deterministic():
    assert encode_index(payload()) == encode_index(payload())


def test_not_gzip_is_rejected():
    with pytest.raises(ValueError, match="not gzip JSON"):
        decode_index(b"plain text")


def test_wrong_schema_version_is_rejected():
    bad = payload()
    bad["schema_version"] = 99
    with pytest.raises(ValueError, match="schema_version"):
        decode_index(encode_index(bad))


def test_gzip_of_non_object_is_rejected():
    with pytest.raises(ValueError, match="not a JSON object"):
        decode_index(gzip.compress(b"[1, 2]"))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["models"][0].pop("parameter_count"),
        lambda p: p["models"][0].pop("name"),
        lambda p: p["models"][0]["gguf_variants"][0].pop("filename"),
        lambda p: p.__setitem__("models", "nope"),
        lambda p: p.__setitem__("benchmark_scores", {"a": "high"}),
        lambda p: p.pop("built_at"),
    ],
)
def test_structure_problems_catch_fields_the_reader_needs(mutate):
    bad = payload()
    mutate(bad)
    assert structure_problems(bad)
