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
    ExecutionRunRepository,
    ProposalRepository,
    VerificationResultRepository,
)
from app.schemas import Resource
from app.tables import FindingRow
from app.verification import (
    AUTO_ROLLBACK_ON,
    auto_rollback_reason,
    should_auto_rollback,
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


def test_policy_auto_rolls_back_only_on_verification_rollback() -> None:
    assert AUTO_ROLLBACK_ON == frozenset({VerificationOutcome.rollback})
    assert should_auto_rollback(VerificationOutcome.rollback) is True
    assert should_auto_rollback(VerificationOutcome.partial) is False
    assert should_auto_rollback(VerificationOutcome.success) is False
    assert should_auto_rollback(VerificationOutcome.inconclusive) is False
    assert auto_rollback_reason("alert: high incident x").startswith("verification_failed:")


def test_regression_apply_detect_fail_rolls_back_with_audit(
    session: Session,
    adapter: SimulatorApplyAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERRAFORM_CHANGES_DIR", str(tmp_path))
    monkeypatch.setenv("OBSERVATION_WINDOW_DAYS", "7")
    _seed_schedule(session, "opt-j5-regression")
    _approve(session, "opt-j5-regression")
    before = adapter._resource("i-dev-026")["schedule"]

    def planted_incidents(resource_id: str) -> list[dict]:
        return [
            {
                "incident_id": "inc-j5-regression",
                "resource_id": resource_id,
                "severity": "high",
                "started_at": "2026-04-02T09:00:00+00:00",
                "summary": "planted failed job after schedule change",
            }
        ]

    monkeypatch.setattr(adapter, "read_incidents", planted_incidents)
    rolled = apply_approved_plan(session, "opt-j5-regression", actor="ada", adapter=adapter)
    verification = VerificationResultRepository(session).for_execution(rolled.execution_id)
    events = ExecutionRunRepository(session).events(rolled.execution_id)
    audit = _api_client(session).get(f"/executions/{rolled.execution_id}/audit")

    assert verification is not None
    assert verification.status == VerificationOutcome.rollback
    assert rolled.status.value == "rolled_back"
    assert rolled.rolled_back_by == "cloudsentry"
    assert rolled.rollback_reason is not None
    assert rolled.rollback_reason.startswith("verification_failed:")
    assert "inc-j5-regression" in rolled.rollback_reason
    assert adapter._resource("i-dev-026")["schedule"] == before
    assert [event.event_type.value for event in events] == ["apply", "rollback"]
    assert events[1].actor == "cloudsentry"
    assert events[1].reason.startswith("verification_failed:")
    assert audit.status_code == 200
    assert audit.json()[1]["event_type"] == "rollback"
    assert audit.json()[1]["reason"].startswith("verification_failed:")


def test_clean_schedule_does_not_auto_rollback(
    session: Session,
    adapter: SimulatorApplyAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERRAFORM_CHANGES_DIR", str(tmp_path))
    monkeypatch.setenv("OBSERVATION_WINDOW_DAYS", "7")
    _seed_schedule(session, "opt-j5-clean")
    _approve(session, "opt-j5-clean")

    applied = apply_approved_plan(session, "opt-j5-clean", actor="ada", adapter=adapter)
    events = ExecutionRunRepository(session).events(applied.execution_id)

    assert applied.status.value == "succeeded"
    assert applied.rolled_back_by is None
    assert [event.event_type.value for event in events] == ["apply"]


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
