"""Admin/debug read API for prediction correction factors."""

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.db import get_session
from app.learning import CorrectionFactor
from app.repositories import CorrectionFactorRepository

router = APIRouter(prefix="/learning", tags=["learning"])


class CorrectionFactorList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[CorrectionFactor]
    total: int


@router.get(
    "/factors",
    response_model=CorrectionFactorList,
    summary="List correction factors",
    description=(
        "Admin/debug listing of learning-store correction factors keyed by "
        "proposal category and workload type (resource environment). "
        "Optional filters: category, workload_type."
    ),
)
def list_correction_factors(
    category: str | None = None,
    workload_type: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> CorrectionFactorList:
    items = CorrectionFactorRepository(session).list(
        category=None if category is None else category.strip(),
        workload_type=None if workload_type is None else workload_type.strip(),
    )
    return CorrectionFactorList(items=items, total=len(items))


@router.get(
    "/factors/{category}",
    response_model=CorrectionFactorList,
    summary="Correction factors for one category",
    description=(
        "Returns learning rows for one proposal category. Pass workload_type to "
        "narrow to a single environment key."
    ),
)
def list_correction_factors_for_category(
    category: str,
    workload_type: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> CorrectionFactorList:
    key = category.strip()
    if not key:
        raise HTTPException(status_code=422, detail="category is required")
    items = CorrectionFactorRepository(session).list(
        category=key,
        workload_type=None if workload_type is None else workload_type.strip(),
    )
    return CorrectionFactorList(items=items, total=len(items))
