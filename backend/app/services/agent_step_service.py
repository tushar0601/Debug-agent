"""Project observable events without returning arbitrary worker text."""

from backend.app.schemas.agent_steps import StepResponse
from shared.models import AgentStep

PUBLIC_STAGES = {
    "simulate_preparation": "Simulated preparation",
    "simulate_investigation": "Simulated investigation",
    "simulate_verification": "Simulated verification",
}


def public_step(step: AgentStep) -> StepResponse:
    # Raw tool names, arguments and output may contain private data. Only
    # explicitly supported tools have public names and stage-specific labels.
    stage = PUBLIC_STAGES.get(step.tool_name)
    return StepResponse(
        id=step.id, job_id=step.job_id, step_number=step.step_number,
        tool_name=step.tool_name if stage else None, status=step.status,
        summary=f"{stage or 'Execution step'} {step.status.value.lower()}.",
        duration_ms=step.duration_ms, created_at=step.created_at,
    )
