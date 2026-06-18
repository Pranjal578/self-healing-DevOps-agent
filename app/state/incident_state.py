"""
app/state/incident_state.py

Defines the canonical IncidentState TypedDict that flows through every
node of the LangGraph workflow. Using TypedDict (instead of a plain dict)
gives LangGraph full schema awareness for checkpointing and tracing.
"""

from __future__ import annotations

from typing import Literal, Optional
from typing_extensions import TypedDict


class IncidentState(TypedDict, total=False):
    """
    Single source of truth for one infrastructure incident as it travels
    through the diagnose → plan → HITL → execute pipeline.

    All fields are Optional so that nodes can add data incrementally
    without needing to pre-populate every key upfront.
    """

    # ── Identity ────────────────────────────────────────────────────────────
    alert_id: str
    """Unique identifier for this incident (UUID, assigned on ingestion)."""

    alert_source: Literal["prometheus", "datadog", "manual"]
    """Which monitoring system triggered the alert."""

    # ── Kubernetes Context ───────────────────────────────────────────────────
    pod_name: str
    """Name of the affected pod."""

    namespace: str
    """Kubernetes namespace the pod lives in (default: 'default')."""

    deployment_name: Optional[str]
    """Owning Deployment, if resolvable."""

    # ── Error Characterisation ───────────────────────────────────────────────
    error_code: str
    """Short error token, e.g. 'OOMKilled', 'CrashLoopBackOff', 'Evicted'."""

    alert_name: str
    """Human-readable alert name from the monitoring system."""

    severity: Literal["critical", "warning", "info"]
    """Severity level of the alert."""

    raw_alert: dict
    """Original, unmodified alert payload for audit purposes."""

    # ── Diagnosis ────────────────────────────────────────────────────────────
    raw_logs: Optional[str]
    """Recent pod logs (last 5 minutes) fetched by the diagnostician."""

    similar_incidents: Optional[list[dict]]
    """
    ChromaDB query results — list of past incidents with fields:
      {id, root_cause, fix_applied, similarity_score}
    """

    root_cause: Optional[str]
    """LLM-generated root cause analysis (1-3 sentences)."""

    # ── Remediation Plan ─────────────────────────────────────────────────────
    proposed_fix: Optional[dict]
    """
    Structured action plan from the planner, e.g.:
      {
        "action": "restart_pod" | "scale_deployment" | "no_action",
        "params": {"pod_name": "...", "namespace": "..."},
        "rationale": "Memory leak detected — restart will clear state.",
        "confidence": 0.92
      }
    """

    # ── Human-in-the-Loop ────────────────────────────────────────────────────
    approval_status: Literal["pending", "approved", "rejected"]
    """Current HITL gate status."""

    slack_ts: Optional[str]
    """Slack message timestamp — used to thread follow-up replies."""

    slack_channel: Optional[str]
    """Slack channel where the approval request was posted."""

    approver: Optional[str]
    """Slack user ID of whoever approved/rejected (if captured)."""

    # ── Execution Result ─────────────────────────────────────────────────────
    execution_result: Optional[str]
    """Human-readable summary of what the executor did and whether it worked."""

    execution_success: Optional[bool]
    """True if the pod returned to Running within the timeout window."""

    # ── Lifecycle Timestamps ─────────────────────────────────────────────────
    created_at: Optional[str]
    """ISO-8601 timestamp when the incident was first ingested."""

    resolved_at: Optional[str]
    """ISO-8601 timestamp when the incident was closed."""
