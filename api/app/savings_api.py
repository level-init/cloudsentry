"""Query realized savings for a proposal and executive aggregates."""

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.db import get_session
from app.execution import RealizedSavings
from app.repositories import ProposalRepository, RealizedSavingsRepository

router = APIRouter(tags=["savings"])


class RealizedSavingsAggregate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: str = Field(min_length=3, max_length=3)
    total_amount: float
    count: int = Field(ge=0)
    items: list[RealizedSavings]


@router.get(
    "/proposals/{proposal_id}/savings",
    response_model=RealizedSavings,
    summary="Realized savings for one proposal",
    description=(
        "Returns the RealizedSavings row linked to the proposal after a successful "
        "or partial verification. Missing proposal or no savings yet returns 404."
    ),
)
def get_proposal_savings(
    proposal_id: str,
    session: Session = Depends(get_session),
) -> RealizedSavings:
    if ProposalRepository(session).get(proposal_id) is None:
        raise HTTPException(status_code=404, detail=f"proposal {proposal_id} not found")
    savings = RealizedSavingsRepository(session).for_proposal(proposal_id)
    if savings is None:
        raise HTTPException(
            status_code=404,
            detail=f"realized savings for {proposal_id} not found",
        )
    return savings


@router.get(
    "/savings",
    response_model=RealizedSavingsAggregate,
    summary="Aggregate realized savings",
    description=(
        "Sums persisted RealizedSavings for one currency (default USD). "
        "Feeds the executive KPI surface (K2)."
    ),
)
def aggregate_realized_savings(
    currency: str = Query(default="USD", min_length=3, max_length=3),
    session: Session = Depends(get_session),
) -> RealizedSavingsAggregate:
    code = currency.strip().upper()
    repo = RealizedSavingsRepository(session)
    total, count = repo.aggregate(currency=code)
    items = [item for item in repo.list_all() if item.currency == code]
    return RealizedSavingsAggregate(
        currency=code,
        total_amount=total,
        count=count,
        items=items,
    )
