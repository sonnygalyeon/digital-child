from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, model_validator

from digital_child.domain.models import StrictModel
from digital_child.infrastructure.repository import SQLiteRepository


class PossibleOutcome(StrictModel):
    position: int
    probability: float = Field(ge=0, le=1)


class ActionForecast(StrictModel):
    action: Literal["left", "right", "observe"]
    outcomes: list[PossibleOutcome]
    expected_progress: float
    uncertainty: float = Field(ge=0, le=1)
    samples: int = Field(ge=0)
    sensor_hint_used: bool = False

    @model_validator(mode="after")
    def valid_distribution(self) -> ActionForecast:
        if (
            not self.outcomes
            or len({o.position for o in self.outcomes}) != len(self.outcomes)
            or not math.isclose(sum(o.probability for o in self.outcomes), 1.0, abs_tol=1e-9)
        ):
            raise ValueError("Прогноз должен содержать различные исходы с суммой вероятностей 1")
        return self

    def probability(self, position: int) -> float:
        return sum(o.probability for o in self.outcomes if o.position == position)


class TransitionEstimate(StrictModel):
    context: str
    samples: int = Field(default=0, ge=0)
    recent: list[int] = Field(default_factory=list, max_length=12)
    brier_sum: float = Field(default=0, ge=0)

    @model_validator(mode="after")
    def valid_signs(self) -> TransitionEstimate:
        if any(sign not in {-1, 0, 1} for sign in self.recent):
            raise ValueError("Некорректное наблюдение единичного движения")
        return self


class TransitionBelief(StrictModel):
    """A decision-local snapshot; no repository access or cross-transaction cache."""

    probabilities: dict[int, float]
    samples: int
    mass: float
    hint_used: bool = False

    def with_hint(self, hint: int) -> TransitionBelief:
        if hint not in {-1, 1}:
            return self
        total = self.mass + 0.5
        probabilities = {
            sign: (p * self.mass + (0.5 if sign == hint else 0)) / total
            for sign, p in self.probabilities.items()
        }
        return TransitionBelief(
            probabilities=probabilities,
            samples=self.samples,
            mass=total,
            hint_used=True,
        )

    def hint_can_change_direction(self) -> bool:
        return abs((self.probabilities[1] - self.probabilities[-1]) * self.mass) <= 0.5

    def forecast(
        self,
        position: int,
        target: int,
        action: Literal["left", "right", "observe"],
    ) -> ActionForecast:
        if action == "observe":
            return ActionForecast(
                action=action,
                outcomes=[PossibleOutcome(position=position, probability=1)],
                expected_progress=0,
                uncertainty=0,
                samples=self.samples,
            )
        direction = 1 if action == "right" else -1
        outcomes = [
            PossibleOutcome(position=position + direction * sign, probability=p)
            for sign, p in self.probabilities.items()
        ]
        entropy = -sum(p * math.log(p) for p in self.probabilities.values()) / math.log(3)
        return ActionForecast(
            action=action,
            outcomes=outcomes,
            samples=self.samples,
            expected_progress=sum(
                o.probability * (abs(position - target) - abs(o.position - target))
                for o in outcomes
            ),
            uncertainty=min(1.0, max(0.0, entropy)),
            sensor_hint_used=self.hint_used,
        )


class WorldModel:
    """An empirical model of observed unit movements, not access to simulator rules."""

    def __init__(self, repository: SQLiteRepository, subject_id: str) -> None:
        self.repository, self.subject_id = repository, subject_id

    def get(self, context: str) -> TransitionEstimate:
        saved = self.repository.load_feature("world_estimate", context, self.subject_id)
        return (
            TransitionEstimate.model_validate(saved)
            if saved
            else TransitionEstimate(context=context)
        )

    @staticmethod
    def _belief(estimate: TransitionEstimate) -> TransitionBelief:
        counts = {-1: 1.0, 0: 0.5, 1: 1.0}
        for sign in estimate.recent:
            counts[sign] += 1.0
        total = sum(counts.values())
        return TransitionBelief(
            probabilities={sign: count / total for sign, count in counts.items()},
            samples=estimate.samples,
            mass=total,
        )

    def belief(self, context: str) -> TransitionBelief:
        return self._belief(self.get(context))

    def distribution(self, context: str, hint: int = 0) -> tuple[dict[int, float], int]:
        belief = self.belief(context).with_hint(hint)
        return belief.probabilities, belief.samples

    def predict(
        self,
        context: str,
        position: int,
        target: int,
        action: Literal["left", "right", "observe"],
        hint: int = 0,
    ) -> ActionForecast:
        return self.belief(context).with_hint(hint).forecast(position, target, action)

    def observe(
        self,
        context: str,
        outcome_id: str,
        before: int,
        after: int,
        forecast: ActionForecast,
    ) -> None:
        if forecast.action == "observe":
            return
        sign = (after - before) * (1 if forecast.action == "right" else -1)
        if sign not in {-1, 0, 1}:
            raise ValueError("Модель поддерживает только единичные перемещения")
        with self.repository.transaction():
            if self.repository.load_feature("world_observation", outcome_id, self.subject_id):
                return
            estimate = self.get(context)
            # Deterministic worlds can change their rule; discard stale local regime evidence.
            if context != "uncertain" and estimate.recent and sign != estimate.recent[-1]:
                estimate.recent = []
            estimate.samples += 1
            estimate.recent = (estimate.recent + [sign])[-12:]
            estimate.brier_sum += sum(
                (o.probability - float(o.position == after)) ** 2 for o in forecast.outcomes
            )
            self.repository.save_feature(
                "world_estimate", context, self.subject_id, estimate.model_dump(mode="json")
            )
            self.repository.save_feature(
                "world_observation",
                outcome_id,
                self.subject_id,
                {
                    "context": context,
                    "forecast": forecast.model_dump(mode="json"),
                    "actual": after,
                },
            )

    def diagnostics(self) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for saved in self.repository.list_features("world_estimate", self.subject_id, 20):
            estimate = TransitionEstimate.model_validate(saved)
            probabilities = self._belief(estimate).probabilities
            result.append(
                {
                    **estimate.model_dump(mode="json"),
                    "probabilities": probabilities,
                    "brier_score": estimate.brier_sum / estimate.samples
                    if estimate.samples
                    else None,
                }
            )
        return result
