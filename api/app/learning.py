"""Learning store for savings prediction correction factors.

Deterministic update rule
-------------------------
Accuracy is ``realized / predicted`` from verification (J3). A **miss** is when
accuracy is defined and ``|accuracy - 1.0| > 0.2`` (outside the savings success
band). On each miss for key ``(category, workload_type)``:

* ``sample_count' = sample_count + 1``
* ``contribution = max(accuracy, MIN_FACTOR)`` so a negative or zero ratio
  (cost went up) still yields a positive correction factor
* ``factor' = round((factor * sample_count + contribution) / sample_count', 6)``
  with ``factor = 1.0`` and ``sample_count = 0`` before the first miss

``last_accuracy`` stores the raw ratio (may be ≤ 0). ``workload_type`` is the
environment of the proposal's first resource (``unknown`` when missing).
The worker G2 calculator multiplies future savings by ``factor`` when
``LEARNING_FACTORS_ENABLED`` is true.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.execution import VerificationResult
from app.verification import SUCCESS_BAND

DEFAULT_FACTOR = 1.0
# Floor for factor contributions; factors must stay > 0 for future multipliers.
MIN_FACTOR = 1e-6


class CorrectionFactor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str = Field(min_length=1)
    workload_type: str = Field(min_length=1)
    factor: float = Field(gt=0)
    sample_count: int = Field(ge=0)
    last_accuracy: float | None = None
    last_verification_id: str | None = None
    updated_at: datetime


def is_prediction_miss(accuracy: float | None) -> bool:
    """True when accuracy is defined and outside the ±20% success band."""
    if accuracy is None:
        return False
    return abs(accuracy - 1.0) > SUCCESS_BAND


def clamp_accuracy_for_factor(accuracy: float) -> float:
    """Keep running-mean contributions positive for use as a multiplier."""
    return max(accuracy, MIN_FACTOR)


def next_correction_factor(
    *,
    current_factor: float,
    sample_count: int,
    accuracy: float,
) -> tuple[float, int]:
    """Apply the deterministic running-mean update. Returns (factor, sample_count)."""
    if sample_count < 0:
        raise ValueError("sample_count must be >= 0")
    n = sample_count + 1
    prior = DEFAULT_FACTOR if sample_count == 0 else current_factor
    contribution = clamp_accuracy_for_factor(accuracy)
    factor = round((prior * sample_count + contribution) / n, 6)
    return factor, n


def workload_type_for_resources(environments: list[str | None]) -> str:
    for environment in environments:
        if environment is not None and environment.strip():
            return environment.strip()
    return "unknown"


def should_record_learning(result: VerificationResult) -> bool:
    return is_prediction_miss(result.accuracy)
