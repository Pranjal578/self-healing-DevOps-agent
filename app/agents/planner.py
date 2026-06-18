"""
app/agents/planner.py

LangGraph node: PLAN

Responsibilities:
  1. Check if ChromaDB returned a high-confidence match (similarity > 0.85).
     If so, reuse that resolution directly (no LLM call needed).
  2. Otherwise, call the LLM with a chain-of-thought prompt to generate a
     structured remediation plan.
  3. Return updated IncidentState with `proposed_fix` populated.

`proposed_fix` schema:
{
  "action":    "restart_pod" | "scale_deployment" | "no_action",
  "params":    { ... action-specific parameters ... },
  "rationale": "Short human-readable explanation.",
  "confidence": 0.0–1.0
}
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from app.state.incident_state import IncidentState
from app.config import get_llm

logger = logging.getLogger(__name__)

# ── Thresholds ────────────────────────────────────────────────────────────────

HIGH_CONFIDENCE_THRESHOLD = 0.85  # Reuse past fix above this similarity score

# ── System Prompt ─────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """\
You are an expert SRE remediation planner for Kubernetes workloads.

Given a root-cause analysis of a failing pod, produce a structured JSON remediation plan.

STRICT OUTPUT FORMAT (JSON only, no markdown fences):
{
  "action": "<restart_pod | scale_deployment | no_action>",
  "params": {
    "pod_name": "<if action is restart_pod>",
    "namespace": "<always required>",
    "deployment_name": "<if action is scale_deployment>",
    "replicas": <integer, if action is scale_deployment>
  },
  "rationale": "<1–2 sentence human-readable justification>",
  "confidence": <float 0.0–1.0>
}

Rules:
- Choose `restart_pod` for: OOMKilled, CrashLoopBackOff, transient errors.
- Choose `scale_deployment` for: high CPU/memory load, scaling issues.
- Choose `no_action` if the root cause is unclear or the fix would be unsafe.
- confidence should reflect how certain you are, given the available evidence.
- Output ONLY valid JSON. No prose before or after.
"""


# ── Node Function ─────────────────────────────────────────────────────────────


def plan(state: IncidentState) -> dict[str, Any]:
    """
    LangGraph node.  Populates `proposed_fix` in the incident state.
    """
    root_cause = state.get("root_cause", "")
    pod_name = state["pod_name"]
    namespace = state.get("namespace", "default")
    deployment_name = state.get("deployment_name")
    similar_incidents = state.get("similar_incidents", [])

    logger.info("[plan] Generating remediation plan for pod=%s", pod_name)

    # ── 1. High-confidence knowledge-base hit → reuse directly ────────────────
    if similar_incidents:
        best = similar_incidents[0]
        score = best.get("similarity_score", 0.0)
        if score >= HIGH_CONFIDENCE_THRESHOLD and best.get("fix_applied"):
            logger.info(
                "[plan] High-confidence KB hit (score=%.2f) — reusing fix: %s",
                score, best["fix_applied"],
            )
            proposed_fix = {
                "action": best["fix_applied"],
                "params": {"pod_name": pod_name, "namespace": namespace},
                "rationale": (
                    f"Reusing fix from a similar past incident "
                    f"(similarity={score:.0%}): {best['root_cause']}"
                ),
                "confidence": score,
            }
            return {"proposed_fix": proposed_fix}

    # ── 2. LLM-generated plan ─────────────────────────────────────────────────
    llm = get_llm(temperature=0.0)  # Deterministic for action planning

    similar_text = ""
    if similar_incidents:
        items = "\n".join(
            f"  - Similarity={s['similarity_score']:.2f}: {s['root_cause']} → fix: {s['fix_applied']}"
            for s in similar_incidents
        )
        similar_text = f"\n\nLow-confidence similar past incidents (for context only):\n{items}"

    user_message = (
        f"Root cause analysis:\n{root_cause}\n\n"
        f"Context:\n"
        f"- Pod: `{pod_name}` (namespace: `{namespace}`)\n"
        f"- Deployment: `{deployment_name or 'unknown'}`\n"
        f"{similar_text}"
    )

    response = llm.invoke(
        [SystemMessage(content=_SYSTEM_PROMPT), HumanMessage(content=user_message)]
    )

    raw = response.content.strip()
    proposed_fix = _parse_fix_json(raw, pod_name, namespace)
    logger.info(
        "[plan] Proposed action=%s confidence=%.2f",
        proposed_fix.get("action"), proposed_fix.get("confidence", 0),
    )

    return {"proposed_fix": proposed_fix}


# ── Helpers ───────────────────────────────────────────────────────────────────


def _parse_fix_json(raw: str, pod_name: str, namespace: str) -> dict:
    """
    Safely parse LLM JSON output.  Falls back to a `no_action` plan on error.
    """
    # Strip accidental markdown code fences
    cleaned = re.sub(r"```(?:json)?", "", raw).strip()
    try:
        plan_dict = json.loads(cleaned)
        # Ensure required keys exist
        plan_dict.setdefault("params", {})
        plan_dict["params"].setdefault("pod_name", pod_name)
        plan_dict["params"].setdefault("namespace", namespace)
        plan_dict.setdefault("confidence", 0.5)
        return plan_dict
    except (json.JSONDecodeError, ValueError) as exc:
        logger.warning("[plan] Failed to parse LLM JSON output: %s\nRaw: %s", exc, raw[:300])
        return {
            "action": "no_action",
            "params": {"pod_name": pod_name, "namespace": namespace},
            "rationale": f"Could not parse LLM remediation plan. Raw output: {raw[:200]}",
            "confidence": 0.0,
        }
