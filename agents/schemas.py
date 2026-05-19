"""
agents/schemas.py — Pydantic output schemas for all LLM structured-output calls.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

IncidentType = Literal[
    "CrashLoopBackOff",
    "OOMKilled",
    "ImagePullBackOff",
    "Pending_Unschedulable",
    "NodeNotReady",
    "PVC_MountFailure",
    "NetworkPolicy_Block",
    "ResourceQuota_Exceeded",
    "Liveness_Probe_Failure",
    "ServiceEndpointsMissing",
    "CreateContainerConfigError",
    "Unknown",
]

Severity = Literal["critical", "high", "medium", "low"]

RemediationAction = Literal[
    "delete_pod",
    "restart_deployment",
    "drain_node",
    "cordon_node",
    "scale_deployment",
    "patch_service_selector",
    "observe_only",
]


class Classification(BaseModel):
    incident_type: IncidentType = "Unknown"
    affected_resource: str = "unknown"
    namespace: str = "default"
    severity: Severity = "high"
    summary: str = ""
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    classification_rationale: str = ""


class HypothesesList(BaseModel):
    hypotheses: list[str] = Field(default_factory=list)


class EvidenceEval(BaseModel):
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    supports: bool = True
    reflection: str = ""


class ReflectionAction(BaseModel):
    action: Literal["CONFIRM", "PRUNE", "EXPAND"] = "PRUNE"
    reason: str = ""


_VALID_ACTIONS = set(RemediationAction.__args__)


class RemediationStep(BaseModel):
    description: str
    action: RemediationAction

    @field_validator("action", mode="before")
    @classmethod
    def coerce_unknown_action(cls, v: object) -> str:
        if isinstance(v, str) and v not in _VALID_ACTIONS:
            return "observe_only"
        return v


class RemediationPlan(BaseModel):
    selected_runbook: str = "None"
    steps: list[RemediationStep] = Field(default_factory=list)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    rationale: str = ""


class JudgeScore(BaseModel):
    score: float = Field(default=0.0, ge=0.0, le=1.0)
    rationale: str = ""


PlannerAction = Literal[
    "investigate",     # run LATS — no diagnosis yet
    "re_investigate",  # re-run LATS — diagnosis weak or runbook match poor
    "re_triage",       # re-classify — diagnosis contradicts incident type
    "remediate",       # generate plan from runbooks
    "hitl",            # await human approval
    "execute",         # run the remediation plan
    "learn",           # synthesise and store new runbook
    "end",             # all done
]


class PlannerDecision(BaseModel):
    action: PlannerAction = "investigate"
    reasoning: str = ""
