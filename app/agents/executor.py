"""
app/agents/executor.py

LangGraph node: EXECUTE

Responsibilities:
  1. Parse the approved `proposed_fix` from the incident state.
  2. Call the appropriate Kubernetes tool (restart_pod / scale_deployment).
  3. Poll until the pod returns to Running status (or times out).
  4. Store the resolved incident in ChromaDB (the "learning loop").
  5. Return updated IncidentState with `execution_result` and `execution_success`.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

import chromadb
from chromadb.utils import embedding_functions

from app.state.incident_state import IncidentState
from app.tools.k8s_tools import (
    restart_pod as _restart_pod,
    scale_deployment as _scale_deployment,
    wait_for_pod_running,
    find_new_pod_name,
)

logger = logging.getLogger(__name__)

# ── ChromaDB (same collection as diagnostician) ───────────────────────────────

_CHROMA_DIR = os.getenv("CHROMA_PERSIST_DIR", "./data/knowledge_base")
_COLLECTION_NAME = "incident_memory"

_chroma_client = chromadb.PersistentClient(path=_CHROMA_DIR)
_embed_fn = embedding_functions.SentenceTransformerEmbeddingFunction(
    model_name="all-MiniLM-L6-v2"
)
_collection = _chroma_client.get_or_create_collection(
    name=_COLLECTION_NAME,
    embedding_function=_embed_fn,
    metadata={"hnsw:space": "cosine"},
)


# ── Node Function ─────────────────────────────────────────────────────────────


def execute(state: IncidentState) -> dict[str, Any]:
    """
    LangGraph node.  Runs the approved remediation and updates the state.
    """
    proposed_fix: dict = state.get("proposed_fix", {})
    action: str = proposed_fix.get("action", "no_action")
    params: dict = proposed_fix.get("params", {})

    pod_name: str = params.get("pod_name", state["pod_name"])
    namespace: str = params.get("namespace", state.get("namespace", "default"))
    deployment_name: str = params.get("deployment_name", "")
    replicas: int = int(params.get("replicas", 1))

    logger.info(
        "[execute] Running action=%s for pod=%s/%s", action, namespace, pod_name
    )

    execution_result: str
    execution_success: bool = False

    # ── Dispatch ───────────────────────────────────────────────────────────
    if action == "restart_pod":
        result_msg = _restart_pod.invoke({"pod_name": pod_name, "namespace": namespace})
        logger.info("[execute] restart_pod result: %s", result_msg)

        # The old pod is gone — find its replacement by app label
        label_selector = f"app={pod_name.rsplit('-', 2)[0]}"  # strip ReplicaSet suffix
        new_pod = find_new_pod_name(label_selector, namespace, timeout_seconds=30)
        target_pod = new_pod or pod_name

        logger.info("[execute] Waiting for pod %s to reach Running...", target_pod)
        execution_success = wait_for_pod_running(target_pod, namespace, timeout_seconds=120)

        if execution_success:
            execution_result = (
                f"✅ Pod `{namespace}/{pod_name}` was restarted successfully. "
                f"Replacement pod `{target_pod}` is Running."
            )
        else:
            execution_result = (
                f"⚠️ Pod `{namespace}/{pod_name}` was deleted but replacement "
                f"`{target_pod}` did not reach Running within 120s. Manual review required."
            )

    elif action == "scale_deployment":
        if not deployment_name:
            execution_result = (
                "❌ scale_deployment action requires `deployment_name` in params, "
                "but none was found. No action taken."
            )
        else:
            result_msg = _scale_deployment.invoke(
                {
                    "deployment_name": deployment_name,
                    "namespace": namespace,
                    "replicas": replicas,
                }
            )
            logger.info("[execute] scale_deployment result: %s", result_msg)
            execution_success = True
            execution_result = (
                f"✅ Deployment `{namespace}/{deployment_name}` scaled to "
                f"{replicas} replica(s). {result_msg}"
            )

    elif action == "no_action":
        execution_result = (
            "ℹ️ Planner chose `no_action`. No Kubernetes changes were applied. "
            f"Rationale: {proposed_fix.get('rationale', 'N/A')}"
        )
        execution_success = True  # Not a failure — just no-op

    else:
        execution_result = f"❌ Unknown action `{action}`. No Kubernetes changes applied."

    logger.info("[execute] Result: %s", execution_result)

    # ── Learning Loop: persist to ChromaDB ───────────────────────────────────
    # Skip upsert for no_action — it wasn't a real remediation worth recording.
    if execution_success and action != "no_action":
        _store_resolved_incident(state, action, execution_result)

    resolved_at = datetime.now(timezone.utc).isoformat()

    return {
        "execution_result": execution_result,
        "execution_success": execution_success,
        "resolved_at": resolved_at,
    }


# ── Helpers ───────────────────────────────────────────────────────────────────


def _store_resolved_incident(
    state: IncidentState,
    fix_applied: str,
    execution_result: str,
) -> None:
    """
    Upsert the resolved incident into ChromaDB so future incidents can
    learn from this resolution.
    """
    alert_id: str = state.get("alert_id", "unknown")
    root_cause: str = state.get("root_cause", "")
    error_code: str = state.get("error_code", "Unknown")
    pod_name: str = state["pod_name"]
    namespace: str = state.get("namespace", "default")

    document = (
        f"error_code={error_code} pod={pod_name} namespace={namespace} "
        f"root_cause={root_cause}"
    )
    metadata = {
        "alert_id": alert_id,
        "error_code": error_code,
        "pod_name": pod_name,
        "namespace": namespace,
        "root_cause": root_cause[:500],
        "fix_applied": fix_applied,
        "execution_result": execution_result[:300],
        "resolved_at": datetime.now(timezone.utc).isoformat(),
    }

    try:
        _collection.upsert(
            ids=[alert_id],
            documents=[document],
            metadatas=[metadata],
        )
        logger.info(
            "[execute] Incident %s stored in knowledge base (total=%d).",
            alert_id, _collection.count(),
        )
    except Exception as exc:
        logger.error("[execute] Failed to store incident in ChromaDB: %s", exc)
