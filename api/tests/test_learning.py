from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.adapters import SimulatorApplyAdapter, apply_approved_plan
from app.db import get_session, sqlalchemy_database_url
from app.learning import (
    DEFAULT_FACTOR,
    MIN_FACTOR,
    is_prediction_miss,
    next_correction_factor,
)
from app.main import create_app
from app.proposals import ApprovalStatus, OptimizationProposal, RiskAssessment
from app.repositories import CorrectionFactorRepository, ProposalRepository
from app.schemas import Resource
from app.tables import FindingRow
from simulator.main import create_app as create_simulator
from tests.support import ensure_resource, simulator_request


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


@pytest.fixture
def adapter() -> SimulatorApplyAdapter:
    client = TestClient(create_simulator())
    return SimulatorApplyAdapter(base_url="http://simulator", request=simulator_request(client))


def test_miss_band_and_deterministic_update_rule() -> None:
    assert is_prediction_miss(None) is False
    assert is_prediction_miss(1.0) is False
    assert is_prediction_miss(0.85) is False
    assert is_prediction_miss(0.79) is True
    assert is_prediction_miss(1.21) is True

    first, n1 = next_correction_factor(
        current_factor=DEFAULT_FACTOR,
        sample_count=0,
        accuracy=0.5,
    )
    assert n1 == 1
    assert first == 0.5

    second, n2 = next_correction_factor(
        current_factor=first,
        sample_count=n1,
        accuracy=0.7,
    )
    assert n2 == 2
    assert second == round((0.5 + 0.7) / 2, 6)

    clamped, n3 = next_correction_factor(
        current_factor=DEFAULT_FACTOR,
        sample_count=0,
        accuracy=-2.0,
    )
    assert n3 == 1
    assert clamped == MIN_FACTOR


def test_prediction_miss_records_correction_factor(
    session: Session,
    adapter: SimulatorApplyAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERRAFORM_CHANGES_DIR", str(tmp_path))
    monkeypatch.setenv("OBSERVATION_WINDOW_DAYS", "7")
    # Inflated predicted savings forces |accuracy - 1| > 0.2 (a miss).
    _seed_schedule(session, "opt-j7-miss", predicted_monthly_savings=1000.0)
    _approve(session, "opt-j7-miss")

    applied = apply_approved_plan(session, "opt-j7-miss", actor="ada", adapter=adapter)
    factor = CorrectionFactorRepository(session).get(
        "development_scheduling",
        "development",
    )
    listed = _api_client(session).get("/learning/factors")
    by_category = _api_client(session).get(
        "/learning/factors/development_scheduling?workload_type=development"
    )

    assert applied.status.value == "succeeded"
    assert factor is not None
    assert factor.category == "development_scheduling"
    assert factor.workload_type == "development"
    assert factor.sample_count == 1
    assert factor.last_accuracy is not None
    assert abs(factor.last_accuracy - 1.0) > 0.2
    assert factor.factor == factor.last_accuracy
    assert factor.last_verification_id is not None
    assert listed.status_code == 200
    assert listed.json()["total"] >= 1
    assert by_category.status_code == 200
    assert by_category.json()["total"] == 1
    assert by_category.json()["items"][0]["factor"] == factor.factor


def test_accurate_prediction_does_not_write_learning_row(
    session: Session,
    adapter: SimulatorApplyAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERRAFORM_CHANGES_DIR", str(tmp_path))
    monkeypatch.setenv("OBSERVATION_WINDOW_DAYS", "7")
    _seed_schedule(session, "opt-j7-hit", predicted_monthly_savings=53.4)
    _approve(session, "opt-j7-hit")

    apply_approved_plan(session, "opt-j7-hit", actor="ada", adapter=adapter)
    factor = CorrectionFactorRepository(session).get(
        "development_scheduling",
        "development",
    )
    assert factor is None


def _api_client(session: Session) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def _seed_schedule(
    session: Session,
    proposal_id: str,
    *,
    predicted_monthly_savings: float,
) -> None:
    ensure_resource(
        session,
        Resource(
            resource_id="i-dev-026",
            resource_type="compute",
            account_id="111111111111",
            environment="development",
            owner="payments",
            team="payments",
            business_criticality="low",
            tags={"environment": "development", "owner": "payments", "team": "payments"},
            sku="m5.large",
        ),
    )
    session.add(
        FindingRow(
            finding_id=f"find-{proposal_id}",
            resource_ids=["i-dev-026"],
            category="development_scheduling",
            summary="schedule a development instance",
            evidence=["weekend cpu"],
        )
    )
    session.flush()
    ProposalRepository(session).create(
        OptimizationProposal(
            proposal_id=proposal_id,
            finding_id=f"find-{proposal_id}",
            resource_ids=["i-dev-026"],
            category="development_scheduling",
            current_monthly_cost=70.08,
            predicted_monthly_cost=16.68,
            predicted_monthly_savings=predicted_monthly_savings,
            confidence=0.8,
            business_criticality="low",
            evidence=["weekend cpu"],
            preconditions=["compute is present"],
            proposed_actions=["schedule i-dev-026 weekdays-09-17"],
            rollback_plan=["schedule i-dev-026 always_on"],
            success_metrics=["weekday schedule is set"],
            approval_status="pending",
            risk_assessment=RiskAssessment(
                risk_score=0.05,
                risk_class="SAFE_AUTOMATION",
                reasons=["development resource"],
            ),
        )
    )


def _approve(session: Session, proposal_id: str) -> None:
    ProposalRepository(session).update_status(
        proposal_id,
        approval_status=ApprovalStatus.approved,
        actor="ada",
        reason="development schedule is allowed",
    )
