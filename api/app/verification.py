"""Predicted vs realized savings math and normalization hooks.

Compares a pre-change baseline to a post-change observation window, projects
both to a monthly rate, and records accuracy against the proposal prediction.
Normalization is a replaceable hook so traffic growth (and similar) can adjust
post-change spend without changing the core comparison.
"""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from typing import Protocol

from app.execution import (
    ExecutionBaseline,
    ObservationWindow,
    ResourceBaseline,
    VerificationOutcome,
)

_SUCCESS_BAND = 0.2


class SavingsNormalizer(Protocol):
    """Adjust projected post-change monthly cents before savings are computed."""

    def normalize_post_monthly_cents(
        self,
        post_monthly_cents: float,
        *,
        baseline: Sequence[ResourceBaseline],
        post_change: Sequence[ResourceBaseline],
    ) -> float: ...


class IdentityNormalizer:
    """No adjustment. Default hook until a traffic or seasonality factor exists."""

    def normalize_post_monthly_cents(
        self,
        post_monthly_cents: float,
        *,
        baseline: Sequence[ResourceBaseline],
        post_change: Sequence[ResourceBaseline],
    ) -> float:
        return post_monthly_cents


class CpuTrafficNormalizer:
    """Scale post spend by baseline/post cpu_percent averages when both exist.

    If average CPU doubles after the change, treat half the post spend as traffic
    growth rather than a failed savings prediction. Falls back to identity when
    samples are missing or the ratio cannot be formed.
    """

    def normalize_post_monthly_cents(
        self,
        post_monthly_cents: float,
        *,
        baseline: Sequence[ResourceBaseline],
        post_change: Sequence[ResourceBaseline],
    ) -> float:
        before = _mean_cpu(baseline)
        after = _mean_cpu(post_change)
        if before is None or after is None or after <= 0:
            return post_monthly_cents
        return post_monthly_cents * (before / after)


def project_monthly_cents(amount_cents: int, window: ObservationWindow) -> float:
    """Project a windowed cost total onto a full calendar-month rate."""
    observed_days = max((window.end - window.start).days, 1)
    if window.year is not None and window.month is not None:
        month_days = calendar.monthrange(window.year, window.month)[1]
    else:
        month_days = 30
    return amount_cents * (month_days / observed_days)


def total_monthly_cents(resources: Sequence[ResourceBaseline]) -> float:
    return sum(
        project_monthly_cents(item.cost.amount_cents, item.cost.window)
        for item in resources
    )


def realized_monthly_savings_dollars(
    baseline: ExecutionBaseline | Sequence[ResourceBaseline],
    post_change: Sequence[ResourceBaseline],
    *,
    normalizer: SavingsNormalizer | None = None,
) -> tuple[float, float]:
    """Return (realized monthly savings dollars, normalization factor applied to post)."""
    resources = baseline.resources if isinstance(baseline, ExecutionBaseline) else baseline
    hook = IdentityNormalizer() if normalizer is None else normalizer
    baseline_monthly = total_monthly_cents(resources)
    post_monthly = total_monthly_cents(post_change)
    adjusted_post = hook.normalize_post_monthly_cents(
        post_monthly,
        baseline=resources,
        post_change=post_change,
    )
    factor = 1.0 if post_monthly == 0 else adjusted_post / post_monthly
    realized = (baseline_monthly - adjusted_post) / 100.0
    return round(realized, 4), round(factor, 6)


def savings_accuracy(predicted: float, realized: float) -> float | None:
    """Ratio of realized to predicted. 1.0 means the prediction matched."""
    if predicted == 0:
        return 1.0 if realized == 0 else None
    return round(realized / predicted, 6)


def outcome_from_accuracy(
    *,
    predicted: float,
    realized: float,
    accuracy: float | None,
) -> VerificationOutcome:
    """Savings-only verdict. Operational signals may refine this later."""
    if accuracy is None:
        return VerificationOutcome.inconclusive
    if predicted <= 0:
        return VerificationOutcome.inconclusive
    if abs(accuracy - 1.0) <= _SUCCESS_BAND:
        return VerificationOutcome.success
    if realized > 0:
        return VerificationOutcome.partial
    return VerificationOutcome.partial


def _mean_cpu(resources: Sequence[ResourceBaseline]) -> float | None:
    values: list[float] = []
    for resource in resources:
        for metric in resource.metrics:
            if metric.name == "cpu_percent" and metric.average is not None:
                values.append(metric.average)
    if not values:
        return None
    return sum(values) / len(values)
