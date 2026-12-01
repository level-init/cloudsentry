"""Predicted vs realized savings math, normalization, and ops impact.

Compares a pre-change baseline to a post-change observation window, projects
both to a monthly rate, and records accuracy against the proposal prediction.
Normalization is a replaceable hook so traffic growth (and similar) can adjust
post-change spend without changing the core comparison. Operational impact
reads simulator incident and metric proxies (alerts / failed-job stand-ins)
and can override the savings-only verdict.
"""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Protocol

from app.execution import (
    ExecutionBaseline,
    ObservationWindow,
    RealizedSavings,
    ResourceBaseline,
    VerificationOutcome,
    VerificationResult,
)
from app.proposals import VerificationStatus

SUCCESS_BAND = 0.2
_SUCCESS_BAND = SUCCESS_BAND
_CPU_PEAK_ALERT = 90.0
_CPU_PEAK_RATIO = 1.5

# Verification outcomes that trigger I6 auto-rollback after observe.
# partial/inconclusive stay human-reviewed; only rollback is a hard fail.
AUTO_ROLLBACK_ON = frozenset({VerificationOutcome.rollback})
AUTO_ROLLBACK_ACTOR = "cloudsentry"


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
        project_monthly_cents(item.cost.amount_cents, item.cost.window) for item in resources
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


def assess_operational_impact(
    *,
    baseline: ExecutionBaseline | None,
    post_change: Sequence[ResourceBaseline],
    incidents: Sequence[Mapping[str, object]],
    window: ObservationWindow,
    deleted_resource_ids: Sequence[str] | None = None,
) -> tuple[VerificationOutcome, list[str]]:
    """Classify ops impact from incidents and metric proxies in the window.

    Proxies (no PagerDuty): high/medium incidents started in the observation
    window stand in for alerts; lost cpu samples after a non-delete change stand
    in for failed jobs; a sharp cpu peak jump is an alert-style regression.
    """
    deleted = {
        resource_id.strip() for resource_id in (deleted_resource_ids or ()) if resource_id.strip()
    }
    reasons: list[str] = []
    worst = VerificationOutcome.success

    for incident in incidents:
        started = _parse_time(incident.get("started_at"))
        if started is None or not (window.start <= started < window.end):
            continue
        severity = str(incident.get("severity") or "").strip().lower()
        incident_id = str(incident.get("incident_id") or "unknown")
        summary = str(incident.get("summary") or "incident").strip() or "incident"
        if severity == "high":
            reasons.append(f"alert: high incident {incident_id} ({summary})")
            worst = _worse(worst, VerificationOutcome.rollback)
        elif severity == "medium":
            reasons.append(f"alert: medium incident {incident_id} ({summary})")
            worst = _worse(worst, VerificationOutcome.partial)

    baseline_by_id = {
        item.resource_id: item for item in ([] if baseline is None else baseline.resources)
    }
    for post in post_change:
        if post.resource_id in deleted:
            continue
        before = baseline_by_id.get(post.resource_id)
        post_cpu = _cpu_metric(post)
        before_cpu = None if before is None else _cpu_metric(before)
        if (
            before_cpu is not None
            and before_cpu.sample_count > 0
            and post_cpu is not None
            and post_cpu.sample_count == 0
        ):
            reasons.append(
                f"failed_job: no cpu_percent samples for {post.resource_id} after change"
            )
            worst = _worse(worst, VerificationOutcome.rollback)
        if (
            before_cpu is not None
            and post_cpu is not None
            and before_cpu.peak is not None
            and post_cpu.peak is not None
            and post_cpu.peak >= _CPU_PEAK_ALERT
            and post_cpu.peak > before_cpu.peak * _CPU_PEAK_RATIO
        ):
            reasons.append(
                f"alert: cpu peak regression on {post.resource_id} "
                f"({before_cpu.peak} → {post_cpu.peak})"
            )
            worst = _worse(worst, VerificationOutcome.rollback)

    if not reasons:
        reasons.append("no operational regressions detected")
    return worst, reasons


def combine_verification_outcomes(
    savings: VerificationOutcome,
    operational: VerificationOutcome,
) -> VerificationOutcome:
    """Ops rollback wins; otherwise the worse of savings and ops."""
    if savings == VerificationOutcome.rollback or operational == VerificationOutcome.rollback:
        return VerificationOutcome.rollback
    return _worse(savings, operational)


def should_auto_rollback(status: VerificationOutcome) -> bool:
    """Policy: only a verification rollback outcome triggers automatic I6."""
    return status in AUTO_ROLLBACK_ON


def auto_rollback_reason(operational_impact: str) -> str:
    """Audit cause recorded when verification policy triggers rollback."""
    detail = operational_impact.strip() or "verification rollback"
    return f"verification_failed: {detail}"


# Persist RealizedSavings for these verification outcomes (feeds K2).
PERSIST_REALIZED_ON = frozenset({VerificationOutcome.success, VerificationOutcome.partial})


def should_persist_realized_savings(status: VerificationOutcome) -> bool:
    return status in PERSIST_REALIZED_ON


def realized_savings_from_verification(result: VerificationResult) -> RealizedSavings | None:
    """Build a RealizedSavings row from a successful/partial verification."""
    if not should_persist_realized_savings(result.status):
        return None
    window = result.observation_window
    if window is None:
        return None
    return RealizedSavings(
        savings_id=f"savings-{result.verification_id}",
        proposal_id=result.proposal_id,
        verification_id=result.verification_id,
        amount=result.realized_monthly_savings,
        period_start=window.start,
        period_end=window.end,
        currency="USD",
    )


def verification_status_for(outcome: VerificationOutcome) -> VerificationStatus:
    return VerificationStatus(outcome.value)


def format_operational_impact(
    *,
    window_days: int,
    predicted: float,
    realized: float,
    accuracy: float | None,
    reasons: Sequence[str],
) -> str:
    savings = (
        f"observed {window_days} simulator day(s); "
        f"realized ${realized:.2f}/mo vs predicted ${predicted:.2f}/mo "
        f"(accuracy={accuracy})"
    )
    return f"{savings}; " + "; ".join(reasons)


def _worse(left: VerificationOutcome, right: VerificationOutcome) -> VerificationOutcome:
    rank = {
        VerificationOutcome.success: 0,
        VerificationOutcome.partial: 1,
        VerificationOutcome.inconclusive: 2,
        VerificationOutcome.rollback: 3,
    }
    return left if rank[left] >= rank[right] else right


def _cpu_metric(resource: ResourceBaseline):
    for metric in resource.metrics:
        if metric.name == "cpu_percent":
            return metric
    return None


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _mean_cpu(resources: Sequence[ResourceBaseline]) -> float | None:
    values: list[float] = []
    for resource in resources:
        for metric in resource.metrics:
            if metric.name == "cpu_percent" and metric.average is not None:
                values.append(metric.average)
    if not values:
        return None
    return sum(values) / len(values)
