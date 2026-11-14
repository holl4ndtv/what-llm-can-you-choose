"""Build the whichllm index and decide whether it is fit to publish."""

from __future__ import annotations

import copy
from datetime import datetime, timezone

from whichllm.models.benchmark_fetch import fetch_benchmark_scores
from whichllm.models.fetcher import (
    ModelFetchReport,
    fetch_model_published_at,
    fetch_models,
    models_to_dicts,
)
from whichllm.models.grouper import group_models
from whichllm.models.hf import _FRONTIER_MODEL_IDS
from whichllm.models.index_format import INDEX_SCHEMA_VERSION, structure_problems

# Publishing gates. A build below these is treated as a broken fetch, not as
# the ecosystem shrinking overnight. Calibrated on a real build on 2026-11-14
# (1414 models, 4719 benchmark ids): the minimums sit near 70% and 50% of it,
# so normal day-to-day churn passes and a lost source or a cut-off model list
# does not.
MIN_MODELS = 1000
MIN_BENCHMARKS = 2500
MIN_FRONTIER_COVERAGE = 0.8
MAX_DROP_FROM_PREVIOUS = 0.2

# Publish dates the model list did not carry are looked up one repository at
# a time. Ask in small batches, and cap a build, to stay inside the Hub's
# rate limit; dates already in the previous index are reused first.
_PUBLISHED_AT_BATCH = 25
_PUBLISHED_AT_MAX_PER_BUILD = 400


async def _fill_published_at(models: list, previous: dict | None) -> int:
    """Fill missing publish dates; returns how many lookups were made."""
    known = {
        m["id"]: m["published_at"]
        for m in (previous or {}).get("models", [])
        if isinstance(m, dict) and m.get("published_at")
    }
    for model in models:
        if not model.published_at and model.id in known:
            model.published_at = known[model.id]
    missing = [m.id for m in models if not m.published_at]
    missing = missing[:_PUBLISHED_AT_MAX_PER_BUILD]
    found: dict[str, str] = {}
    for start in range(0, len(missing), _PUBLISHED_AT_BATCH):
        found.update(
            await fetch_model_published_at(missing[start : start + _PUBLISHED_AT_BATCH])
        )
    for model in models:
        if not model.published_at and model.id in found:
            model.published_at = found[model.id]
    return len(missing)


async def build_index(
    *,
    previous: dict | None = None,
    whichllm_version: str = "unknown",
    git_commit: str = "unknown",
) -> tuple[dict, ModelFetchReport]:
    """Fetch models, benchmark scores and publish dates into an index payload.

    Models are stored exactly as a live fetch saves them to the local cache
    (ungrouped), so the client groups and ranks them the same way.
    """
    report = ModelFetchReport()
    models = await fetch_models(include_vision=True, report=report)
    # The builder always fetches every source; the client decides whether to
    # use them (--all-sources), just as it does with its own benchmark cache.
    scores = await fetch_benchmark_scores()
    date_lookups = await _fill_published_at(models, previous)

    # Group a copy only for the stats: grouping rewrites family ids, and the
    # client groups the catalog itself.
    families = len(group_models(copy.deepcopy(models)))

    payload = {
        "schema_version": INDEX_SCHEMA_VERSION,
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "builder": {"whichllm_version": whichllm_version, "git_commit": git_commit},
        "stats": {
            "models": len(models),
            "families": families,
            "benchmarks": len(scores),
            "published_dates": sum(1 for m in models if m.published_at),
            "published_date_lookups": date_lookups,
            "gguf_repos": sum(1 for m in models if m.gguf_variants),
            "frontier_failed": len(report.failed),
            "frontier_unavailable": len(report.unavailable),
        },
        "models": models_to_dicts(models),
        "benchmark_scores": dict(sorted(scores.items())),
    }
    return payload, report


def quality_problems(
    payload: dict, report: ModelFetchReport, previous: dict | None = None
) -> list[str]:
    """Reasons not to publish this build; empty when it is fit to publish.

    ``previous`` is the last published index, or None on the first build (or
    when it could not be read): then the drop checks are skipped.
    """
    problems = structure_problems(payload)
    if problems:
        return problems

    models = payload["models"]
    scores = payload["benchmark_scores"]
    if not report.complete:
        problems.append(
            f"{len(report.failed)} catalog requests failed after retries: "
            + ", ".join(report.failed[:5])
        )
    if len(models) < MIN_MODELS:
        problems.append(f"only {len(models)} models (minimum {MIN_MODELS})")
    if len(scores) < MIN_BENCHMARKS:
        problems.append(f"only {len(scores)} benchmark ids (minimum {MIN_BENCHMARKS})")

    ids = {m["id"] for m in models}
    expected = [i for i in _FRONTIER_MODEL_IDS if i not in report.unavailable]
    covered = sum(1 for i in expected if i in ids)
    if expected and covered / len(expected) < MIN_FRONTIER_COVERAGE:
        problems.append(
            f"curated recent models: {covered} of {len(expected)} present "
            f"(minimum {MIN_FRONTIER_COVERAGE:.0%})"
        )

    if isinstance(previous, dict):
        for key, now in (("models", len(models)), ("benchmark_scores", len(scores))):
            before = len(previous.get(key) or [])
            if before and now < before * (1 - MAX_DROP_FROM_PREVIOUS):
                problems.append(
                    f"{key} dropped from {before} to {now} since the previous index"
                )
    return problems
