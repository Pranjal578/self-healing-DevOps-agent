"""
app/graph/workflow.py

LangGraph state machine for the Self-Healing DevOps Agent.

Graph topology:
  START
    │
    ▼
  [diagnose_node]          ← Fetch logs + root-cause analysis
    │
    ▼
  [plan_node]              ← Remediation strategy (KB lookup or LLM)
    │
    ▼
  [hitl_node]              ← Slack message + graph INTERRUPT (pauses here)
    │
    ├── approved ──────────▶ [execute_node]
    │                              │
    │                              ▼
    │                        [notify_success_node]
    │                              │
    │                              ▼
    │                            END
    │
    └── rejected ──────────▶ [notify_rejected_node]
                                   │
                                   ▼
                                 END

Checkpointing:
  Uses langgraph.checkpoint.memory.MemorySaver for single-node deployments.
  Swap for AsyncRedisSaver when scaling horizontally.

LangSmith tracing is automatically enabled when LANGCHAIN_TRACING_V2=true.
"""

from __future__ import annotations

import logging
import os
from typing import Literal

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.agents.diagnostician import diagnose
from app.agents.executor import execute
from app.agents.planner import plan
from app.state.incident_state import IncidentState
from app.services.slack_service import send_approval_request, send_followup

logger = logging.getLogger(__name__)


# ── Node Definitions ──────────────────────────────────────────────────────────


def diagnose_node(state: IncidentState, config: RunnableConfig) -> dict:
    """Wrapper: delegates to the diagnostician agent."""
    logger.info("[graph] ▶ diagnose_node  alert_id=%s", state.get("alert_id"))
    return diagnose(state)


def plan_node(state: IncidentState, config: RunnableConfig) -> dict:
    """Wrapper: delegates to the planner agent."""
    logger.info("[graph] ▶ plan_node  alert_id=%s", state.get("alert_id"))
    return plan(state)


def hitl_node(state: IncidentState, config: RunnableConfig) -> dict:
    """
    Human-in-the-loop gate.

    1. Sends an approval message to Slack with [Approve] / [Reject] links.
    2. Calls `interrupt()` — this suspends graph execution and persists the
       checkpoint.  The graph resumes when the FastAPI /approve or /reject
       endpoint calls graph.invoke() with the approval decision injected.
    """
    alert_id = state.get("alert_id", "unknown")
    logger.info("[graph] ▶ hitl_node  alert_id=%s — sending Slack message", alert_id)

    slack_ts, slack_channel = send_approval_request(state)

    # Pause execution — the runtime saves a checkpoint here.
    # The value passed to interrupt() is surfaced to the caller (FastAPI).
    human_decision: Literal["approved", "rejected"] = interrupt(
        {
            "type": "approval_request",
            "alert_id": alert_id,
            "message": "Waiting for human approval via Slack.",
        }
    )

    logger.info(
        "[graph] ◀ hitl_node resumed  alert_id=%s decision=%s",
        alert_id, human_decision,
    )

    return {
        "approval_status": human_decision,
        "slack_ts": slack_ts,
        "slack_channel": slack_channel,
    }


def execute_node(state: IncidentState, config: RunnableConfig) -> dict:
    """Wrapper: delegates to the executor agent."""
    logger.info("[graph] ▶ execute_node  alert_id=%s", state.get("alert_id"))
    return execute(state)


def notify_success_node(state: IncidentState, config: RunnableConfig) -> dict:
    """Post a success summary back to the Slack thread."""
    logger.info("[graph] ▶ notify_success_node  alert_id=%s", state.get("alert_id"))
    result = state.get("execution_result", "Remediation complete.")
    success = state.get("execution_success", False)

    icon = "✅" if success else "⚠️"
    send_followup(
        channel=state.get("slack_channel", ""),
        thread_ts=state.get("slack_ts", ""),
        text=f"{icon} *Remediation complete*\n{result}",
    )
    return {}


def notify_rejected_node(state: IncidentState, config: RunnableConfig) -> dict:
    """Post a rejection notice back to the Slack thread."""
    logger.info("[graph] ▶ notify_rejected_node  alert_id=%s", state.get("alert_id"))
    send_followup(
        channel=state.get("slack_channel", ""),
        thread_ts=state.get("slack_ts", ""),
        text=(
            "🚫 *Remediation rejected by operator.*\n"
            f"Alert `{state.get('alert_id')}` has been closed without action.\n"
            f"Proposed fix: {state.get('proposed_fix', {}).get('rationale', 'N/A')}"
        ),
    )
    return {"approval_status": "rejected"}


# ── Routing ───────────────────────────────────────────────────────────────────


def route_after_hitl(
    state: IncidentState,
) -> Literal["execute_node", "notify_rejected_node"]:
    """Conditional edge: route based on the human's decision."""
    status = state.get("approval_status", "rejected")
    if status == "approved":
        return "execute_node"
    return "notify_rejected_node"


# ── Checkpointer Factory ─────────────────────────────────────────────────────


def _build_checkpointer():
    """
    Return the best available LangGraph checkpointer.

    Priority:
      1. RedisSaver (langgraph-checkpoint-redis) — if REDIS_URL is set and
         the package is installed.  Checkpoints survive server restarts.
      2. MemorySaver — silent fallback for local development (checkpoints
         are lost on restart).
    """
    import os

    redis_url = os.getenv("REDIS_URL", "").strip()
    if redis_url:
        try:
            from langgraph.checkpoint.redis import RedisSaver  # noqa: PLC0415
            import redis as redis_lib  # noqa: PLC0415

            conn = redis_lib.from_url(redis_url, socket_connect_timeout=2)
            conn.ping()  # Fail fast if Redis is unreachable
            checkpointer = RedisSaver(conn)
            logger.info(
                "[graph] LangGraph checkpointer: Redis (%s).",
                redis_url.split("@")[-1],
            )
            return checkpointer
        except ImportError:
            logger.warning(
                "[graph] langgraph-checkpoint-redis not installed — "
                "run: pip install langgraph-checkpoint-redis"
            )
        except Exception as exc:
            logger.warning(
                "[graph] Redis checkpointer unavailable (%s) — falling back.", exc
            )

    checkpointer = MemorySaver()
    logger.info("[graph] LangGraph checkpointer: MemorySaver (non-persistent).")
    return checkpointer


# ── Graph Assembly ────────────────────────────────────────────────────────────


def build_graph() -> StateGraph:
    """Construct and compile the LangGraph state machine."""
    builder = StateGraph(IncidentState)

    # Nodes
    builder.add_node("diagnose_node", diagnose_node)
    builder.add_node("plan_node", plan_node)
    builder.add_node("hitl_node", hitl_node)
    builder.add_node("execute_node", execute_node)
    builder.add_node("notify_success_node", notify_success_node)
    builder.add_node("notify_rejected_node", notify_rejected_node)

    # Edges
    builder.add_edge(START, "diagnose_node")
    builder.add_edge("diagnose_node", "plan_node")
    builder.add_edge("plan_node", "hitl_node")
    builder.add_conditional_edges(
        "hitl_node",
        route_after_hitl,
        {
            "execute_node": "execute_node",
            "notify_rejected_node": "notify_rejected_node",
        },
    )
    builder.add_edge("execute_node", "notify_success_node")
    builder.add_edge("notify_success_node", END)
    builder.add_edge("notify_rejected_node", END)

    return builder.compile(checkpointer=_build_checkpointer())


# ── Singleton Graph Instance ──────────────────────────────────────────────────

graph = build_graph()
logger.info("[graph] LangGraph compiled successfully.")


# ── Public API ────────────────────────────────────────────────────────────────


def start_incident(initial_state: IncidentState) -> dict:
    """
    Kick off a new incident run.  The graph will pause at hitl_node.

    Args:
        initial_state: Populated IncidentState (pod_name, namespace, etc.)

    Returns:
        The graph output dict (will contain interrupt info when paused at HITL).
    """
    thread_id = initial_state["alert_id"]
    config: RunnableConfig = {"configurable": {"thread_id": thread_id}}

    logger.info("[graph] Starting incident run for thread_id=%s", thread_id)
    result = graph.invoke(initial_state, config=config)
    return result


def resume_incident(alert_id: str, decision: Literal["approved", "rejected"]) -> dict:
    """
    Resume a paused incident graph with the human's approval decision.

    Args:
        alert_id: The alert_id used as thread_id when the run was started.
        decision: "approved" or "rejected".

    Returns:
        The final graph output dict.
    """
    config: RunnableConfig = {"configurable": {"thread_id": alert_id}}

    logger.info(
        "[graph] Resuming incident thread_id=%s with decision=%s",
        alert_id, decision,
    )
    # Pass the decision as the value that interrupt() returns inside hitl_node
    result = graph.invoke(
        {"approval_status": decision},
        config=config,
    )
    return result
