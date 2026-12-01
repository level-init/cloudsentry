from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import sqlalchemy_database_url
from app.proposals import Finding
from app.repositories import (
    CorrectionFactorRepository,
    CostRecordRepository,
    FindingRepository,
    ResourceRepository,
)
from app.schemas import CostRecord, Resource
from app.tables import CorrectionFactorRow
from worker.proposals import propose
from worker.savings import schedule_savings


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine(sqlalchemy_database_url())
    try:
        connection = engine.connect()
    except Exception as exc:
        pytest.skip(f"Postgres is not available: {exc}")
    transaction = connection.begin()
    bound = Session(bind=connection)
    try:
        yield bound
    finally:
        bound.close()
        transaction.rollback()
        connection.close()
        engine.dispose()


def test_enabled_learning_shifts_next_prediction(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LEARNING_FACTORS_ENABLED", "true")
    _plant_schedule_finding(session)
    raw = schedule_savings(7008)
    _store_factor(session, factor=0.5)

    created = propose(session).created
    ours = [item for item in created if item.finding_id == "development_scheduling-i-learn-sched"]
    assert len(ours) == 1
    proposal = ours[0]
    expected_savings = int(round(raw.savings_cents * 0.5)) / 100
    assert proposal.predicted_monthly_savings == expected_savings
    assert proposal.current_monthly_cost == 70.08
    assert proposal.predicted_monthly_cost == round(
        proposal.current_monthly_cost - expected_savings, 2
    )
    assert "learning_factor 0.5" in proposal.evidence


def test_disabled_learning_keeps_raw_g2_estimate(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LEARNING_FACTORS_ENABLED", "false")
    _plant_schedule_finding(session)
    _store_factor(session, factor=0.5)
    raw = schedule_savings(7008)

    created = propose(session).created
    ours = [item for item in created if item.finding_id == "development_scheduling-i-learn-sched"]
    assert len(ours) == 1
    proposal = ours[0]
    assert proposal.predicted_monthly_savings == raw.savings_cents / 100
    assert all(not line.startswith("learning_factor ") for line in proposal.evidence)


def _store_factor(session: Session, *, factor: float) -> None:
    session.add(
        CorrectionFactorRow(
            category="development_scheduling",
            workload_type="development",
            factor=factor,
            sample_count=1,
            last_accuracy=factor,
            last_verification_id="verification-fixture",
            updated_at=datetime(2026, 4, 8, tzinfo=UTC),
        )
    )
    session.flush()
    assert CorrectionFactorRepository(session).get("development_scheduling", "development") is not (
        None
    )


def _plant_schedule_finding(session: Session) -> None:
    ResourceRepository(session).upsert(
        Resource(
            resource_id="i-learn-sched",
            resource_type="compute",
            account_id="111111111111",
            environment="development",
            owner="payments",
            team="payments",
            business_criticality="low",
            tags={"environment": "development", "owner": "payments", "team": "payments"},
            sku="m5.large",
        )
    )
    CostRecordRepository(session).upsert_many(
        [
            CostRecord(
                resource_id="i-learn-sched",
                period_start=datetime(2026, 3, 1, tzinfo=UTC),
                period_end=datetime(2026, 4, 1, tzinfo=UTC),
                amount=70.08,
                currency="USD",
            )
        ]
    )
    FindingRepository(session).upsert(
        Finding(
            finding_id="development_scheduling-i-learn-sched",
            resource_ids=["i-learn-sched"],
            category="development_scheduling",
            summary="schedule development compute",
            evidence=[
                "weekend_avg 40",
                "weekday_avg 40",
                "monthly_cost_cents 7008",
            ],
        )
    )
