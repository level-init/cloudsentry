from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.adapters import SimulatorApplyAdapter, apply_approved_plan
from app.db import get_session, sqlalchemy_database_url
from app.execution import VerificationOutcome
from app.main import create_app
from app.proposals import ApprovalStatus, OptimizationProposal, RiskAssessment
from app.repositories import (
    ProposalRepository,
    RealizedSavingsRepository,
    VerificationResultRepository,
)
from app.schemas import Resource
from app.tables import FindingRow
from app.verification import (
    PERSIST_REALIZED_ON,
    realized_savings_from_verification,
    should_persist_realized_savings,
)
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


def test_persist_policy_covers_success_and_partial() -> None:
    assert PERSIST_REALIZED_ON == frozenset(
        {VerificationOutcome.success, VerificationOutcome.partial}
    )
    assert should_persist_realized_savings(VerificationOutcome.success) is True
    assert should_persist_realized_savings(VerificationOutcome.rollback) is False


def test_successful_verify_persists_realized_savings_queryable(
    session: Session,
    adapter: SimulatorApplyAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERRAFORM_CHANGES_DIR", str(tmp_path))
    monkeypatch.setenv("OBSERVATION_WINDOW_DAYS", "7")
    _seed_schedule(session, "opt-j6-savings")
    _approve(session, "opt-j6-savings")

    applied = apply_approved_plan(session, "opt-j6-savings", actor="ada", adapter=adapter)
    verification = VerificationResultRepository(session).for_execution(applied.execution_id)
    savings = RealizedSavingsRepository(session).for_proposal("opt-j6-savings")
    proposal = ProposalRepository(session).get("opt-j6-savings")
    client = _api_client(session)
    by_proposal = client.get("/proposals/opt-j6-savings/savings")
    aggregate = client.get("/savings")
    missing = client.get("/proposals/opt-missing/savings")

    assert applied.status.value == "succeeded"
    assert verification is not None
    assert verification.status == VerificationOutcome.success
    assert savings is not None
    assert savings.proposal_id == "opt-j6-savings"
    assert savings.verification_id == verification.verification_id
    assert savings.amount == verification.realized_monthly_savings
    assert savings.period_start == verification.observation_window.start
    assert savings.period_end == verification.observation_window.end
    assert proposal is not None
    assert proposal.verification_status.value == "success"
    assert proposal.realized_savings == savings.amount
    assert by_proposal.status_code == 200
    assert by_proposal.json()["savings_id"] == savings.savings_id
    assert by_proposal.json()["amount"] == savings.amount
    assert aggregate.status_code == 200
    assert aggregate.json()["count"] >= 1
    assert aggregate.json()["total_amount"] >= savings.amount
    assert any(item["proposal_id"] == "opt-j6-savings" for item in aggregate.json()["items"])
    assert missing.status_code == 404
    assert realized_savings_from_verification(verification) is not None


def test_rollback_verification_does_not_persist_savings(
    session: Session,
    adapter: SimulatorApplyAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERRAFORM_CHANGES_DIR", str(tmp_path))
    monkeypatch.setenv("OBSERVATION_WINDOW_DAYS", "7")
    _seed_schedule(session, "opt-j6-rollback")
    _approve(session, "opt-j6-rollback")

    def planted_incidents(resource_id: str) -> list[dict]:
        return [
            {
                "incident_id": "inc-j6-regression",
                "resource_id": resource_id,
                "severity": "high",
                "started_at": "2026-04-02T09:00:00+00:00",
                "summary": "planted failed job",
            }
        ]

    monkeypatch.setattr(adapter, "read_incidents", planted_incidents)
    rolled = apply_approved_plan(session, "opt-j6-rollback", actor="ada", adapter=adapter)
    verification = VerificationResultRepository(session).for_execution(rolled.execution_id)
    savings = RealizedSavingsRepository(session).for_proposal("opt-j6-rollback")
    proposal = ProposalRepository(session).get("opt-j6-rollback")
    by_proposal = _api_client(session).get("/proposals/opt-j6-rollback/savings")

    assert rolled.status.value == "rolled_back"
    assert verification is not None
    assert verification.status == VerificationOutcome.rollback
    assert savings is None
    assert proposal is not None
    assert proposal.verification_status.value == "rollback"
    assert proposal.realized_savings is None
    assert by_proposal.status_code == 404


def _api_client(session: Session) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def _seed_schedule(session: Session, proposal_id: str) -> None:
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
            predicted_monthly_savings=53.4,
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
