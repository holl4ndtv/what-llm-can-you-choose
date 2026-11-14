"""The whichllm index: one prebuilt file with the model catalog and scores.

A scheduled CI job builds the index from Hugging Face and the benchmark
sources and publishes it on GitHub Pages. The client downloads one file
instead of making hundreds of Hub requests on a cache miss.

Layout (``schema_version`` 1)::

    {
      "schema_version": 1,
      "built_at": "2026-11-14T03:00:00Z",
      "builder": {"whichllm_version": "...", "git_commit": "..."},
      "stats": {"models": 1129, "benchmarks": 4715, ...},
      "models": [... models_to_dicts(...) ...],
      "benchmark_scores": {"org/model": 0-100, ...}
    }

``models`` hold exactly what a live fetch writes to the local model cache,
so a client reading the index ranks the same way it would after a live fetch.
"""

from __future__ import annotations

import gzip
import json

INDEX_SCHEMA_VERSION = 1
INDEX_FILENAME = "index.json.gz"
META_FILENAME = "index-meta.json"
DEFAULT_INDEX_URL = (
    f"https://holl4ndtv.github.io/what-llm-can-you-choose/index/v1/{INDEX_FILENAME}"
)

# Fields dicts_to_models reads without a default; a model without them would
# make the client fail instead of falling back to a live fetch.
_REQUIRED_MODEL_FIELDS = {
    "id": str,
    "name": str,
    "parameter_count": int,
}


def encode_index(payload: dict) -> bytes:
    """Gzip-encoded JSON; identical payloads give identical bytes."""
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return gzip.compress(data.encode("utf-8"), mtime=0)


def decode_index(raw: bytes) -> dict:
    """Decode an index file; raises ValueError if it is not a valid index."""
    try:
        payload = json.loads(gzip.decompress(raw).decode("utf-8"))
    except (OSError, EOFError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"index is not gzip JSON: {e}") from e
    problems = structure_problems(payload)
    if problems:
        raise ValueError("; ".join(problems))
    return payload


def _model_ok(model: object) -> bool:
    if not isinstance(model, dict):
        return False
    for key, kind in _REQUIRED_MODEL_FIELDS.items():
        value = model.get(key)
        if not isinstance(value, kind) or isinstance(value, bool):
            return False
    variants = model.get("gguf_variants", [])
    return isinstance(variants, list) and all(
        isinstance(v, dict)
        and isinstance(v.get("filename"), str)
        and isinstance(v.get("quant_type"), str)
        and isinstance(v.get("file_size_bytes"), int)
        for v in variants
    )


def structure_problems(payload: object) -> list[str]:
    """Shape checks every reader relies on."""
    if not isinstance(payload, dict):
        return ["index is not a JSON object"]
    problems = []
    if payload.get("schema_version") != INDEX_SCHEMA_VERSION:
        problems.append(
            f"schema_version {payload.get('schema_version')!r} is not "
            f"{INDEX_SCHEMA_VERSION}"
        )
    if not isinstance(payload.get("built_at"), str):
        problems.append("built_at is missing")
    models = payload.get("models")
    if not isinstance(models, list) or not all(_model_ok(m) for m in models):
        problems.append(
            "models must be a list of objects with id, name and parameter_count"
        )
    scores = payload.get("benchmark_scores")
    if not isinstance(scores, dict) or not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in scores.values()
    ):
        problems.append("benchmark_scores must map ids to numbers")
    if not isinstance(payload.get("stats", {}), dict):
        problems.append("stats must be an object")
    return problems
