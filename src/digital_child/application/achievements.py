from __future__ import annotations

from typing import TYPE_CHECKING

from digital_child.domain.models import GoalStatus
from digital_child.planning.achievement import GoalContract, GoalCriterion, GoalEvaluation

if TYPE_CHECKING:
    from digital_child.application.agent import DigitalChildAgent


class AchievementService:
    def __init__(self, agent: DigitalChildAgent) -> None:
        self.agent = agent

    def contract(self, goal_id: str, person_id: str | None = None) -> GoalContract | None:
        contract = self.agent.achievements.get(goal_id)
        if contract and person_id is not None and contract.person_id != person_id:
            raise ValueError("Критерии не найдены")
        return contract

    def configure(
        self,
        goal_id: str,
        criteria: list[GoalCriterion],
        person_id: str,
    ) -> GoalContract:
        agent = self.agent
        agent.initiative.invalidate()
        with agent._interaction_lock:
            self.contract(goal_id, person_id)
            return agent.achievements.configure(goal_id, criteria, person_id, agent.clock.now())

    def evaluate(self, goal_id: str, person_id: str | None = None) -> GoalEvaluation:
        agent = self.agent
        with agent._interaction_lock, agent.repository.transaction():
            contract = self.contract(goal_id, person_id)
            if contract is None:
                raise ValueError("Критерии цели не найдены")
            result = self._evaluate_locked(contract)
            assert result is not None
            return result

    def _evaluate_locked(
        self,
        contract: GoalContract,
        *,
        automatic: bool = False,
    ) -> GoalEvaluation | None:
        agent = self.agent
        goal = agent.repository.get_goal(contract.goal_id)
        if goal is None:
            raise ValueError("Цель не найдена")
        if automatic and (goal.protected or goal.status != GoalStatus.ACTIVE):
            return None
        before = {"goal.status": goal.status.value, "goal.progress": goal.progress}
        result = agent.achievements.evaluate(
            goal.id,
            agent.clock.now(),
            contract=contract,
            goal=goal,
            automatic=automatic,
        )
        if result.goal_updated:
            agent.timeline.record(
                "goal_evaluation",
                f"Критерии цели: {goal.title}",
                before,
                {"goal.status": goal.status.value, "goal.progress": goal.progress},
                person_id=contract.person_id,
                related_records={
                    "goal_contract_revision": result.contract_id,
                    "goal_assessment": result.id,
                },
                now=result.evaluated_at,
            )
        return result

    def confirm(
        self,
        goal_id: str,
        criterion_id: str,
        note: str,
        passed: bool = True,
        person_id: str | None = None,
    ) -> GoalEvaluation:
        agent = self.agent
        agent.initiative.invalidate()
        with agent._interaction_lock, agent.repository.transaction():
            contract = self.contract(goal_id, person_id)
            if contract is None:
                raise ValueError("Критерии цели не найдены")
            agent.achievements.confirm(
                goal_id,
                criterion_id,
                note,
                agent.clock.now(),
                passed,
                contract=contract,
            )
            result = self._evaluate_locked(contract)
            assert result is not None
            return result

    def evaluate_record(self, kind: str, record_id: str) -> GoalEvaluation | None:
        agent = self.agent
        with agent._interaction_lock, agent.repository.transaction():
            saved = (
                agent.repository.load_feature(
                    "goal_contract_binding", kind + ":" + record_id, agent.identity.id
                )
                or {}
            )
            goal_id = saved.get("goal_id")
            if not isinstance(goal_id, str):
                return None
            contract = agent.achievements.get(goal_id)
            if contract is None or contract.id != saved.get("contract_id"):
                return None
            return self._evaluate_locked(contract, automatic=True)
