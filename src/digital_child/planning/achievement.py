from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import Field, model_validator

from digital_child.domain.models import Goal, GoalStatus, StrictModel
from digital_child.infrastructure.repository import SQLiteRepository
from digital_child.planning.action_plans import PlanEnvironment
from digital_child.planning.projects import ProjectManager


class GoalCriterion(StrictModel):
    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=100)
    kind: Literal["project_verified", "plan_completed", "operator_check"]
    label: str = Field(min_length=1, max_length=500)
    record_id: str | None = Field(default=None, max_length=200)
    min_sources: int = Field(default=0, ge=0, le=8)
    min_milestones: int = Field(default=1, ge=1, le=32)

    @model_validator(mode="after")
    def valid_target(self) -> GoalCriterion:
        if (self.kind == "operator_check") != (self.record_id is None):
            raise ValueError(
                "Для проверяемого артефакта нужен record_id; для operator_check он не нужен"
            )
        if self.kind != "project_verified" and (self.min_sources or self.min_milestones != 1):
            raise ValueError("Пороги источников и этапов применимы только к проекту")
        return self


class GoalContract(StrictModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    goal_id: str
    person_id: str
    created_at: datetime
    criteria: list[GoalCriterion] = Field(min_length=1, max_length=8)


class CriterionResult(StrictModel):
    criterion_id: str
    passed: bool
    explanation: str
    evidence_ids: list[str] = Field(default_factory=list)


class GoalEvaluation(StrictModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    goal_id: str
    contract_id: str
    evaluated_at: datetime
    achieved: bool
    progress: float
    goal_updated: bool
    results: list[CriterionResult]
    reused: bool = False


class _ArtifactProof(StrictModel):
    valid: bool = False
    explanation: str
    milestones: int = 0
    evidence_ids: list[str] = Field(default_factory=list)


class AchievementBook:
    def __init__(
        self,
        repository: SQLiteRepository,
        subject_id: str,
        projects: ProjectManager,
        plans: PlanEnvironment,
    ) -> None:
        self.repository, self.subject_id = repository, subject_id
        self.projects, self.plans = projects, plans

    def get(self, goal_id: str) -> GoalContract | None:
        saved = self.repository.load_feature("goal_contract", goal_id, self.subject_id)
        return GoalContract.model_validate(saved) if saved else None

    def last_evaluation(
        self,
        goal_id: str,
        *,
        contract: GoalContract,
    ) -> GoalEvaluation | None:
        saved = self.repository.load_feature("goal_evaluation", goal_id, self.subject_id)
        if contract.goal_id != goal_id or saved is None or saved.get("contract_id") != contract.id:
            return None
        return GoalEvaluation.model_validate(saved)

    @staticmethod
    def _binding(criterion: GoalCriterion) -> str:
        return criterion.kind + ":" + str(criterion.record_id)

    def configure(
        self,
        goal_id: str,
        criteria: list[GoalCriterion],
        person_id: str,
        now: datetime,
    ) -> GoalContract:
        goal = self.repository.get_goal(goal_id)
        if (
            goal is None
            or goal.protected
            or goal.status not in {GoalStatus.ACTIVE, GoalStatus.PAUSED}
        ):
            raise ValueError("Нужна активная или приостановленная незащищённая цель")
        contract = GoalContract(
            goal_id=goal_id,
            person_id=person_id,
            created_at=now,
            criteria=criteria,
        )
        if len({c.id for c in criteria}) != len(criteria):
            raise ValueError("Идентификаторы критериев должны различаться")
        targets = {self._binding(c): c for c in criteria if c.record_id is not None}
        bindings = self.repository.load_features("goal_contract_binding", targets, self.subject_id)
        for key, criterion in targets.items():
            if criterion.kind == "project_verified":
                project = self.projects.get(str(criterion.record_id))
                if project.person_id not in {person_id, "agent"} or project.goal_id != goal_id:
                    raise ValueError(
                        "Проект должен принадлежать собеседнику и быть связан с этой целью"
                    )
            else:
                self.plans.get(str(criterion.record_id))
            binding = bindings.get(key, {})
            if binding.get("goal_id") not in {None, goal_id}:
                raise ValueError("Артефакт уже используется критерием другой цели")
        with self.repository.transaction():
            # Selection can run on the cognitive thread while criteria are configured.
            goal = self.repository.get_goal(goal_id)
            if (
                goal is None
                or goal.protected
                or goal.status not in {GoalStatus.ACTIVE, GoalStatus.PAUSED}
            ):
                raise ValueError("Состояние цели изменилось; настройка критериев отменена")
            old = self.get(goal_id)
            if old:
                old_keys = {self._binding(c) for c in old.criteria if c.record_id is not None}
                for key in old_keys - targets.keys():
                    self.repository.save_feature(
                        "goal_contract_binding",
                        key,
                        self.subject_id,
                        {"goal_id": None},
                    )
            self.repository.save_feature(
                "goal_contract", goal_id, self.subject_id, contract.model_dump(mode="json")
            )
            self.repository.save_feature(
                "goal_contract_revision",
                contract.id,
                self.subject_id,
                contract.model_dump(mode="json"),
            )
            for key in targets:
                self.repository.save_feature(
                    "goal_contract_binding",
                    key,
                    self.subject_id,
                    {"goal_id": goal_id, "contract_id": contract.id},
                )
            goal.success_criteria = [c.label for c in criteria]
            goal.progress, goal.updated_at = 0, now
            self.repository.save_goal(goal)
        return contract

    def confirm(
        self,
        goal_id: str,
        criterion_id: str,
        note: str,
        now: datetime,
        passed: bool = True,
        *,
        contract: GoalContract | None = None,
    ) -> None:
        contract = contract or self.get(goal_id)
        if (
            contract is None
            or contract.goal_id != goal_id
            or not any(
                c.id == criterion_id and c.kind == "operator_check" for c in contract.criteria
            )
        ):
            raise ValueError("Ручной критерий не найден")
        if not 1 <= len(note.strip()) <= 2000:
            raise ValueError("Нужно пояснение проверки: 1–2000 символов")
        self.repository.save_feature(
            "goal_confirmation",
            contract.id + ":" + criterion_id,
            self.subject_id,
            {"note": note.strip(), "passed": passed, "checked_at": now.isoformat()},
        )

    def _proof(self, contract: GoalContract, criterion: GoalCriterion) -> _ArtifactProof:
        try:
            if criterion.kind == "plan_completed":
                plan = self.plans.get(str(criterion.record_id))
                explanation = "Числовые контрольные точки: " + plan.status
                if plan.status != "completed":
                    return _ArtifactProof(explanation=explanation)
                keys = [s.episode_id for s in plan.steps if s.episode_id]
                existing = self.repository.existing_episode_ids(keys)
                valid = bool(
                    plan.steps
                    and plan.position == plan.waypoints[-1]
                    and len(keys) == len(plan.steps)
                    and len(existing) == len(plan.steps)
                )
                return _ArtifactProof(
                    valid=valid,
                    explanation=explanation
                    + ("" if valid else "; состояние или эпизоды не подтверждены"),
                    evidence_ids=sorted(existing),
                )
            project = self.projects.get(str(criterion.record_id))
            if project.goal_id != contract.goal_id or project.person_id not in {
                contract.person_id,
                "agent",
            }:
                return _ArtifactProof(explanation="Связь проекта с целью или владельцем изменилась")
            if project.status != "completed":
                return _ArtifactProof(
                    explanation=f"Проект {project.status}; финальная проверка отложена"
                )
            if not project.steps or len(project.steps) % 3:
                raise ValueError("Неполная последовательность действий проекта")
            sources: set[str] = set()
            milestones = 0
            for index in range(0, len(project.steps), 3):
                search, write, read = project.steps[index : index + 3]
                if (
                    [s.tool for s in (search, write, read)]
                    != ["memory_search", "note_write", "note_read"]
                    or any(s.status != "completed" for s in (search, write, read))
                    or write.result is None
                    or read.result is None
                    or not read.result.verified
                    or read.result.sha256 != write.result.sha256
                ):
                    raise ValueError("Запись и чтение этапа не подтверждены")
                self.projects.tools.verify(project.id, write.id, write.result.sha256)
                milestones += 1
                if search.result:
                    sources.update(search.result.episode_ids)
            accessible = self.repository.accessible_episode_ids(
                sources, self.subject_id, contract.person_id
            )
            return _ArtifactProof(
                valid=True,
                explanation="Файлы и этапы проверены",
                milestones=milestones,
                evidence_ids=sorted(accessible),
            )
        except (OSError, ValueError) as exc:
            return _ArtifactProof(explanation=f"Свидетельство недоступно: {str(exc)[:500]}")

    def _check(
        self,
        contract: GoalContract,
        criterion: GoalCriterion,
        proofs: dict[str, _ArtifactProof],
        confirmations: dict[str, dict[str, object]],
    ) -> CriterionResult:
        result = CriterionResult(
            criterion_id=criterion.id, passed=False, explanation="Ожидается результат"
        )
        if criterion.kind == "operator_check":
            saved = confirmations.get(contract.id + ":" + criterion.id)
            if saved:
                result.passed = saved.get("passed") is True
                result.explanation = str(saved.get("note", ""))
            return result
        key = self._binding(criterion)
        if key not in proofs:
            proofs[key] = self._proof(contract, criterion)
        proof = proofs[key]
        result.passed, result.explanation = proof.valid, proof.explanation
        result.evidence_ids = list(proof.evidence_ids)
        if proof.valid and criterion.kind == "project_verified":
            result.passed = (
                proof.milestones >= criterion.min_milestones
                and len(proof.evidence_ids) >= criterion.min_sources
            )
            result.explanation = (
                f"Проверено этапов: {proof.milestones}/{criterion.min_milestones}; "
                f"различных источников: {len(proof.evidence_ids)}/{criterion.min_sources}. "
                "Содержательная истинность выдержек этим не подтверждается."
            )
        return result

    def evaluate(
        self,
        goal_id: str,
        now: datetime,
        *,
        contract: GoalContract | None = None,
        goal: Goal | None = None,
        automatic: bool = False,
    ) -> GoalEvaluation:
        contract = contract or self.get(goal_id)
        goal = goal or self.repository.get_goal(goal_id)
        if contract is None or goal is None or contract.goal_id != goal_id or goal.id != goal_id:
            raise ValueError("Цель или структурированные критерии не найдены")
        confirmations = self.repository.load_features(
            "goal_confirmation",
            (contract.id + ":" + c.id for c in contract.criteria if c.kind == "operator_check"),
            self.subject_id,
        )
        proofs: dict[str, _ArtifactProof] = {}
        results = [self._check(contract, c, proofs, confirmations) for c in contract.criteria]
        progress = sum(r.passed for r in results) / len(results)
        achieved = all(r.passed for r in results)
        desired_status = GoalStatus.COMPLETED if achieved else goal.status
        update = (
            not goal.protected
            and goal.status == GoalStatus.ACTIVE
            and (goal.progress != progress or goal.status != desired_status)
        )
        if automatic and not update:
            previous = self.last_evaluation(goal_id, contract=contract)
            if previous and previous.results == results:
                return previous.model_copy(update={"goal_updated": False, "reused": True})
        report = GoalEvaluation(
            goal_id=goal_id,
            contract_id=contract.id,
            evaluated_at=now,
            achieved=achieved,
            progress=progress,
            goal_updated=update,
            results=results,
        )
        with self.repository.transaction():
            if update:
                goal.progress, goal.updated_at, goal.status = progress, now, desired_status
                self.repository.save_goal(goal)
            payload = report.model_dump(mode="json")
            self.repository.save_feature("goal_evaluation", goal_id, self.subject_id, payload)
            self.repository.save_feature("goal_assessment", report.id, self.subject_id, payload)
        return report
