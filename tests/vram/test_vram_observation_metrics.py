from __future__ import annotations

import logging

from prometheus_client.parser import text_string_to_metric_families

from cubie.core.observability.metrics import (
    increment_oom_retry_total,
    record_vram_observation,
    render_metrics,
)


def _sample_value(
    payload: str,
    sample_name: str,
    labels: dict[str, str],
) -> float | None:
    for family in text_string_to_metric_families(payload):
        for sample in family.samples:
            if sample.name == sample_name and dict(sample.labels) == labels:
                return float(sample.value)
    return None


def test_record_vram_observation_sets_gauge_without_drift(caplog) -> None:
    model = "metrics-under-manifest"

    with caplog.at_level(logging.WARNING, logger="cubie.core.observability.metrics"):
        record_vram_observation(model, "inference", 900, 1_000)

    payload = render_metrics(ready=True)
    labels = {"model": model, "kind": "inference"}
    assert _sample_value(payload, "cubie_vram_observed_mb", labels) == 900.0
    assert _sample_value(payload, "cubie_vram_drift_detected_total", labels) is None
    assert "vram.drift_detected" not in caplog.text


def test_record_vram_observation_counts_and_logs_drift(caplog) -> None:
    model = "metrics-over-manifest"

    with caplog.at_level(logging.WARNING, logger="cubie.core.observability.metrics"):
        record_vram_observation(model, "weight", 1_201, 1_200)

    payload = render_metrics(ready=True)
    labels = {"model": model, "kind": "weight"}
    assert _sample_value(payload, "cubie_vram_observed_mb", labels) == 1_201.0
    assert _sample_value(payload, "cubie_vram_drift_detected_total", labels) == 1.0
    assert (
        "vram.drift_detected model=metrics-over-manifest "
        "kind=weight observed=1201 declared=1200"
    ) in caplog.text


def test_record_vram_observation_normalizes_model_kind_and_peak() -> None:
    record_vram_observation("  MixedCaseModel  ", "  Inference  ", -10, 0)

    payload = render_metrics(ready=True)
    labels = {"model": "mixedcasemodel", "kind": "inference"}
    assert _sample_value(payload, "cubie_vram_observed_mb", labels) == 0.0
    assert _sample_value(payload, "cubie_vram_drift_detected_total", labels) is None


def test_increment_oom_retry_total_counts_all_outcomes() -> None:
    before_payload = render_metrics(ready=True)
    before = {
        outcome: _sample_value(
            before_payload,
            "cubie_oom_retry_total",
            {"outcome": outcome},
        )
        or 0.0
        for outcome in ("success", "fail", "no_peer")
    }

    for outcome in before:
        increment_oom_retry_total(outcome=outcome)

    after_payload = render_metrics(ready=True)
    for outcome, before_value in before.items():
        assert (
            _sample_value(
                after_payload,
                "cubie_oom_retry_total",
                {"outcome": outcome},
            )
            == before_value + 1.0
        )
