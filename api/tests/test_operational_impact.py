from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.adapters import SimulatorApplyAdapter, apply_approved_plan
from app.db import sqlalchemy_database_url
from app.execution import (
    BaselineCost,
    BaselineMetric,
    ExecutionBaseline,
    ObservationWindow,
    ResourceBaseline,
    VerificationOutcome,
)
from app.proposals import ApprovalStatus, OptimizationProposal, RiskAssessment
from app.repositories import ProposalRepository, VerificationResultRepository
from app.schemas import Resource
from app.tables import FindingRow
from app.verification import (
    assess_operational_impact,
    combine_verification_outcomes,
)
from simulator.main import create_app as create_simulator
from tests.support import ensure_resource, simulator_request

_START = datetime(2026, 4, 1, tzinfo=timezone.utc)
_WINDOW = ObservationWindow(
    start=_START,
    end=datetime(2026, 4, 8, tzinfo=timezone.utc),
    grain="day",
    year=2026,
    month=4,
)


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


def test_clean_signals_are_success() -> None:
    baseline = _baseline(cpu_peak=40.0, samples=24)
    post = [_resource("i-1", cpu_peak=38.0, samples=24)]
    status, reasons = assess_operational_impact(
        baseline=baseline,
        post_change=post,
        incidents=[],
        window=_WINDOW,
    )
    assert status == VerificationOutcome.success
    assert reasons == ["no operational regressions detected"]


def test_high_incident_in_window_is_rollback() -> None:
    baseline = _baseline(cpu_peak=40.0, samples=24)
    post = [_resource("i-1", cpu_peak=38.0, samples=24)]
    status, reasons = assess_operational_impact(
        baseline=baseline,
        post_change=post,
        incidents=[
            {
                "incident_id": "inc-reg-1",
                "resource_id": "i-1",
                "severity": "high",
                "started_at": "2026-04-03T12:00:00+00:00",
                "summary": "failed health check after change",
            }
        ],
        window=_WINDOW,
    )
    assert status == VerificationOutcome.rollback
    assert any("alert: high incident inc-reg-1" in reason for reason in reasons)


def test_lost_cpu_samples_are_failed_job_rollback() -> None:
    baseline = _baseline(cpu_peak=40.0, samples=24)
    post = [_resource("i-1", cpu_peak=None, samples=0)]
    status, reasons = assess_operational_impact(
        baseline=baseline,
        post_change=post,
        incidents=[],
        window=_WINDOW,
    )
    assert status == VerificationOutcome.rollback
    assert any("failed_job:" in reason for reason in reasons)


def test_delete_skips_lost_sample_check() -> None:
    baseline = _baseline(cpu_peak=40.0, samples=24)
    post = [_resource("i-1", cpu_peak=None, samples=0)]
    status, reasons = assess_operational_impact(
        baseline=baseline,
        post_change=post,
        incidents=[],
        window=_WINDOW,
        deleted_resource_ids=["i-1"],
    )
    assert status == VerificationOutcome.success
    assert reasons == ["no operational regressions detected"]


def test_ops_rollback_overrides_savings_success() -> None:
    assert (
        combine_verification_outcomes(
            VerificationOutcome.success,
            VerificationOutcome.rollback,
        )
        == VerificationOutcome.rollback
    )


def test_clean_dev_schedule_verifies_success(
    session: Session,
    adapter: SimulatorApplyAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERRAFORM_CHANGES_DIR", str(tmp_path))
    monkeypatch.setenv("OBSERVATION_WINDOW_DAYS", "7")
    _seed_schedule(session, "opt-j4-clean")
    _approve(session, "opt-j4-clean")

    applied = apply_approved_plan(session, "opt-j4-clean", actor="ada", adapter=adapter)
    verification = VerificationResultRepository(session).for_execution(applied.execution_id)

    assert applied.status.value == "succeeded"
    assert verification is not None
    assert verification.status == VerificationOutcome.success
    assert "no operational regressions detected" in verification.operational_impact


def test_planted_regression_incident_flips_to_rollback(
    session: Session,
    adapter: SimulatorApplyAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERRAFORM_CHANGES_DIR", str(tmp_path))
    monkeypatch.setenv("OBSERVATION_WINDOW_DAYS", "7")
    _seed_schedule(session, "opt-j4-regression")
    _approve(session, "opt-j4-regression")

    def planted_incidents(resource_id: str) -> list[dict]:
        return [
            {
                "incident_id": "inc-j4-regression",
                "resource_id": resource_id,
                "severity": "high",
                "started_at": "2026-04-02T09:00:00+00:00",
                "summary": "planted failed job after schedule change",
            }
        ]

    monkeypatch.setattr(adapter, "read_incidents", planted_incidents)
    applied = apply_approved_plan(session, "opt-j4-regression", actor="ada", adapter=adapter)
    verification = VerificationResultRepository(session).for_execution(applied.execution_id)

    assert verification is not None
    assert verification.status == VerificationOutcome.rollback
    assert "alert: high incident inc-j4-regression" in verification.operational_impact
    # Failed verification policy auto-rolls the run back (J5).
    assert applied.status.value == "rolled_back"
    assert applied.rolled_back_by == "cloudsentry"
    assert applied.rollback_reason is not None
    assert applied.rollback_reason.startswith("verification_failed:")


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


def _baseline(*, cpu_peak: float, samples: int) -> ExecutionBaseline:
    return ExecutionBaseline(
        captured_at=_START,
        source="synthetic",
        resources=[_resource("i-1", cpu_peak=cpu_peak, samples=samples)],
    )


def _resource(
    resource_id: str,
    *,
    cpu_peak: float | None,
    samples: int,
) -> ResourceBaseline:
    window = ObservationWindow(
        start=datetime(2026, 3, 1, tzinfo=timezone.utc),
        end=_START,
        grain="day",
        year=2026,
        month=3,
    )
    return ResourceBaseline(
        resource_id=resource_id,
        cost=BaselineCost(amount_cents=7008, currency="USD", window=window),
        metrics=[
            BaselineMetric(
                name="cpu_percent",
                unit="percent",
                average=None if cpu_peak is None else cpu_peak * 0.5,
                peak=cpu_peak,
                sample_count=samples,
                window=window,
            )
        ],
    )
