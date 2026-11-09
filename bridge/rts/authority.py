from __future__ import annotations

from .contracts import Command, TaskStatus
from .observations import Observation


def task_delegations(
    observation: Observation,
    tasks: object,
    roster: object,
    production: object | None = None,
) -> tuple[Command, ...]:
    own = {unit.unit_id: unit for unit in observation.own}
    commands = []
    for task in sorted(tasks.tasks.values(), key=lambda item: item.task_id):
        if task.status is not TaskStatus.RUNNING:
            continue
        unit_ids = sorted({
            member
            for squad_id in task.squad_ids
            for member in roster.members(squad_id)
            if member in own and not own[member].delegated
        })
        infrastructure_ids = set()
        if production is not None:
            for plan in production.plans_for_task(task.task_id):
                for item in plan.items:
                    factory = item.factory
                    if factory in own and not own[factory].delegated:
                        infrastructure_ids.add(factory)
        if not unit_ids and not infrastructure_ids:
            continue
        commands.append(Command(
            request_id=f"delegate:{observation.match_id}:{task.task_id}:{task.revision}:{observation.seq}",
            task_id=task.task_id,
            actor=task.assignee,
            verb="delegate",
            created_game_s=observation.game_s,
            valid_until_s=min(task.due_game_s, observation.game_s + 30),
            base_seq=observation.seq,
            payload={
                "unit_ids": unit_ids,
                "infrastructure_ids": sorted(infrastructure_ids),
                "squad_ids": list(task.squad_ids),
            },
        ))
    return tuple(commands)
