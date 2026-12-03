"""Persisted visit identity, independent of vacation and per-area floor control."""

from dataclasses import asdict, dataclass
from typing import Any

from ...core.store_validation import checked_fields, dataclass_schema


@dataclass
class VisitState:
    """Keep the start after the house clears its planned start at activation."""

    active: bool = False
    activated_at: float | None = None
    planned_start: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "VisitState":
        return cls(**checked_fields(data, dataclass_schema(cls)))

    def update(self, active: bool, start: float | None, now: float) -> bool:
        """Return whether area warmup memory belongs to an ended/replaced visit."""
        reset = False
        if not active:
            reset = self.active or self.planned_start != start
            self.activated_at = None
            self.planned_start = start
        elif self.activated_at is None:
            # Old stores / HA down at activation: prefer a known scheduled beginning.
            planned = start if start is not None else self.planned_start
            self.activated_at = planned if planned is not None and planned <= now else now
        self.active = active
        return reset

    @property
    def beginning(self) -> float | None:
        if (
            self.planned_start is not None
            and self.activated_at is not None
            and self.planned_start <= self.activated_at
        ):
            return self.planned_start
        return self.activated_at
