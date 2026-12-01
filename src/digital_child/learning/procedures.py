from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Literal

from pydantic import Field, model_validator

from digital_child.domain.models import StrictModel
from digital_child.infrastructure.repository import SQLiteRepository

if TYPE_CHECKING:
    from digital_child.planning.action_plans import ActionPlan, PlanStep


class ProcedureExample(StrictModel):
    plan_id: str
    kind: str
    episode_ids: list[str] = Field(min_length=2, max_length=4)

    @model_validator(mode="after")
    def distinct_evidence(self) -> ProcedureExample:
        if len(set(self.episode_ids)) != len(self.episode_ids):
            raise ValueError("Движения образца должны иметь разные эпизоды")
        return self


class ProceduralSkill(StrictModel):
    id: str
    family: Literal["unit_navigation"] = "unit_navigation"
    control_sign: Literal[-1, 1]
    policy: list[Literal["toward_target"]] = Field(min_length=2, max_length=4)
    source_plans: list[str] = Field(default_factory=list, max_length=20)
    source_kinds: list[str] = Field(default_factory=list, max_length=10)
    episode_ids: list[str] = Field(default_factory=list, max_length=40)
    source_examples: list[ProcedureExample] = Field(default_factory=list, max_length=20)
    executions: int = Field(default=0, ge=0)
    successes: int = Field(default=0, ge=0)
    recent: list[bool] = Field(default_factory=list, max_length=8)
    updated_at: datetime

    @model_validator(mode="after")
    def consistent_history(self) -> ProceduralSkill:
        if self.successes > self.executions:
            raise ValueError("Число успехов превышает число применений навыка")
        if len({e.plan_id for e in self.source_examples}) != len(self.source_examples):
            raise ValueError("Один план не должен считаться несколькими подтверждениями")
        return self


class ProcedureMemory:
    """Goal-relative action sequences, acquired from distinct observed plans."""

    def __init__(self, repository: SQLiteRepository, subject_id: str) -> None:
        self.repository, self.subject_id = repository, subject_id

    def history(self) -> list[ProceduralSkill]:
        return [
            ProceduralSkill.model_validate(item)
            for item in self.repository.list_features("procedural_skill", self.subject_id, 20)
        ]

    def _save(self, skill: ProceduralSkill) -> None:
        self.repository.save_feature(
            "procedural_skill", skill.id, self.subject_id, skill.model_dump(mode="json")
        )

    def acquire(self, plan: ActionPlan) -> None:
        if plan.status != "completed":
            return
        segment: list[PlanStep] = []
        candidates: dict[str, list[PlanStep]] = {}
        for step in plan.steps:
            valid = (
                step.action != "observe"
                and step.attribution.effect > 0
                and step.prediction_error == 0
                and step.episode_id is not None
                and step.learned_sign_after in {-1, 1}
            )
            if not valid or (
                segment
                and (
                    segment[-1].target_before != step.target_before
                    or segment[-1].learned_sign_after != step.learned_sign_after
                )
            ):
                segment = []
            if not valid:
                continue
            segment.append(step)
            segment = segment[-4:]
            if len(segment) < 2:
                continue
            key = f"unit:{step.learned_sign_after}:{len(segment)}"
            candidates.setdefault(key, list(segment))
        if not candidates:
            return
        with self.repository.transaction():
            acquisitions = self.repository.load_features(
                "procedure_acquisition",
                (key + ":" + plan.id for key in candidates),
                self.subject_id,
            )
            records = self.repository.load_features("procedural_skill", candidates, self.subject_id)
            available = self.repository.existing_episode_ids(
                step.episode_id
                for steps in candidates.values()
                for step in steps
                if step.episode_id
            )
            for key, steps in candidates.items():
                episode_ids = [s.episode_id for s in steps if s.episode_id]
                if len(set(episode_ids)) != len(steps) or not set(episode_ids).issubset(available):
                    continue
                acquisition = key + ":" + plan.id
                saved = records.get(key)
                skill = (
                    ProceduralSkill.model_validate(saved)
                    if saved
                    else ProceduralSkill(
                        id=key,
                        control_sign=-1 if steps[0].learned_sign_after == -1 else 1,
                        policy=["toward_target"] * len(steps),
                        updated_at=plan.updated_at,
                    )
                )
                if acquisition in acquisitions and any(
                    e.plan_id == plan.id for e in skill.source_examples
                ):
                    continue
                # Old records gain explicit provenance without counting a new demonstration.
                skill.source_plans = list(dict.fromkeys(skill.source_plans + [plan.id]))[-20:]
                skill.source_kinds = list(dict.fromkeys(skill.source_kinds + [plan.kind]))[-10:]
                skill.episode_ids = list(dict.fromkeys(skill.episode_ids + episode_ids))[-40:]
                skill.source_examples = (
                    [e for e in skill.source_examples if e.plan_id != plan.id]
                    + [ProcedureExample(plan_id=plan.id, kind=plan.kind, episode_ids=episode_ids)]
                )[-20:]
                skill.updated_at = max(skill.updated_at, plan.updated_at)
                self._save(skill)
                if acquisition not in acquisitions:
                    self.repository.save_feature(
                        "procedure_acquisition",
                        acquisition,
                        self.subject_id,
                        {"plan_id": plan.id, "kind": plan.kind, "skill_id": key},
                    )

    def suggest(
        self,
        probabilities: dict[int, float],
        distance: int,
        *,
        allow_single: bool = False,
        preferred_id: str | None = None,
    ) -> ProceduralSkill | None:
        candidates = [
            s
            for s in self.history()
            if (
                len(s.source_examples) >= 2
                and distance >= (1 if allow_single and s.id == preferred_id else 2)
                and probabilities.get(s.control_sign, 0) >= 0.65
                and sum(not value for value in s.recent[-3:]) < 2
            )
        ]
        if not candidates:
            return None
        available = self.repository.existing_episode_ids(
            key for s in candidates for e in s.source_examples for key in e.episode_ids
        )
        candidates = [
            s
            for s in candidates
            if len({e.plan_id for e in s.source_examples if set(e.episode_ids).issubset(available)})
            >= 2
        ]
        return max(
            candidates,
            key=lambda s: (
                s.id == preferred_id,
                (1 + s.successes) / (2 + s.executions),
                min(distance, len(s.policy)),
                s.id,
            ),
            default=None,
        )

    def record_use(self, step: PlanStep, now: datetime) -> None:
        if not step.procedure_id:
            return
        with self.repository.transaction():
            if self.repository.load_feature("procedure_use", step.id, self.subject_id):
                return
            saved = self.repository.load_feature(
                "procedural_skill", step.procedure_id, self.subject_id
            )
            if saved is None:
                return
            skill = ProceduralSkill.model_validate(saved)
            success = step.attribution.effect > 0 and step.learned_sign_after == skill.control_sign
            skill.executions += 1
            skill.successes += int(success)
            skill.recent = (skill.recent + [success])[-8:]
            skill.updated_at = now
            self._save(skill)
            self.repository.save_feature(
                "procedure_use",
                step.id,
                self.subject_id,
                {
                    "skill_id": skill.id,
                    "success": success,
                    "episode_id": step.episode_id,
                },
            )
