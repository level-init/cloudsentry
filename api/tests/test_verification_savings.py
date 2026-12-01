from datetime import datetime, timezone

from app.execution import (
    BaselineCost,
    BaselineMetric,
    ExecutionBaseline,
    ObservationWindow,
    ResourceBaseline,
    VerificationOutcome,
)
from app.verification import (
    CpuTrafficNormalizer,
    IdentityNormalizer,
    outcome_from_accuracy,
    project_monthly_cents,
    realized_monthly_savings_dollars,
    savings_accuracy,
)

_MARCH = ObservationWindow(
    start=datetime(2026, 3, 1, tzinfo=timezone.utc),
    end=datetime(2026, 4, 1, tzinfo=timezone.utc),
    grain="day",
    year=2026,
    month=3,
)
_APRIL_WEEK = ObservationWindow(
    start=datetime(2026, 4, 1, tzinfo=timezone.utc),
    end=datetime(2026, 4, 8, tzinfo=timezone.utc),
    grain="day",
    year=2026,
    month=4,
)


def test_project_full_month_stays_monthly() -> None:
    # Full March at $70.08/mo stays $70.08 after projection.
    assert project_monthly_cents(7008, _MARCH) == 7008.0


def test_project_seven_day_window_to_april_month() -> None:
    # Seven April days at the scheduled rate project to the monthly rate.
    # Scheduled m5.large ≈ 40/168 of 7008 → 1669 monthly; 7/30 of that ≈ 390.
    seven_day_cents = 390
    assert round(project_monthly_cents(seven_day_cents, _APRIL_WEEK), 2) == 1671.43


def test_realized_matches_predicted_within_success_band() -> None:
    baseline = _baseline(7008, cpu=20.0)
    # Seven days of ~$16.69/mo scheduled rate.
    post = [_resource("i-1", 390, _APRIL_WEEK, cpu=18.0)]
    realized, factor = realized_monthly_savings_dollars(baseline, post)
    predicted = 53.4
    accuracy = savings_accuracy(predicted, realized)

    assert factor == 1.0
    assert realized == round((7008 - project_monthly_cents(390, _APRIL_WEEK)) / 100, 4)
    assert accuracy is not None
    assert abs(accuracy - 1.0) < 0.02
    assert (
        outcome_from_accuracy(
            predicted=predicted,
            realized=realized,
            accuracy=accuracy,
        )
        == VerificationOutcome.success
    )


def test_partial_when_realized_is_positive_but_far_from_predicted() -> None:
    baseline = _baseline(10000, cpu=10.0)
    post = [_resource("i-1", 7000, _MARCH, cpu=10.0)]
    realized, _ = realized_monthly_savings_dollars(baseline, post)
    predicted = 80.0
    accuracy = savings_accuracy(predicted, realized)

    assert realized == 30.0
    assert accuracy == 0.375
    assert (
        outcome_from_accuracy(
            predicted=predicted,
            realized=realized,
            accuracy=accuracy,
        )
        == VerificationOutcome.partial
    )


def test_cpu_traffic_normalizer_attributes_growth_away_from_post_spend() -> None:
    baseline = _baseline(10000, cpu=10.0)
    # Spend doubled with CPU; identity would show negative savings.
    post = [_resource("i-1", 20000, _MARCH, cpu=20.0)]
    identity = realized_monthly_savings_dollars(baseline, post, normalizer=IdentityNormalizer())
    adjusted = realized_monthly_savings_dollars(baseline, post, normalizer=CpuTrafficNormalizer())

    assert identity[0] == -100.0
    assert adjusted[0] == 0.0
    assert adjusted[1] == 0.5


def test_accuracy_undefined_when_predicted_zero_and_realized_nonzero() -> None:
    assert savings_accuracy(0.0, 12.0) is None
    assert savings_accuracy(0.0, 0.0) == 1.0
    assert (
        outcome_from_accuracy(
            predicted=0.0,
            realized=0.0,
            accuracy=1.0,
        )
        == VerificationOutcome.inconclusive
    )


def _baseline(amount_cents: int, *, cpu: float) -> ExecutionBaseline:
    return ExecutionBaseline(
        captured_at=datetime(2026, 4, 1, tzinfo=timezone.utc),
        source="synthetic",
        resources=[_resource("i-1", amount_cents, _MARCH, cpu=cpu)],
    )


def _resource(
    resource_id: str,
    amount_cents: int,
    window: ObservationWindow,
    *,
    cpu: float,
) -> ResourceBaseline:
    return ResourceBaseline(
        resource_id=resource_id,
        cost=BaselineCost(amount_cents=amount_cents, currency="USD", window=window),
        metrics=[
            BaselineMetric(
                name="cpu_percent",
                unit="percent",
                average=cpu,
                peak=cpu,
                sample_count=24,
                window=window,
            )
        ],
    )
