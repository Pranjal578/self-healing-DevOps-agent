"""
app/agents/diagnostician.py

LangGraph node: DIAGNOSE

Responsibilities:
  1. Fetch recent pod logs from Kubernetes.
  2. Query ChromaDB for semantically similar past incidents.
  3. Send logs + similar incidents to the LLM for root-cause analysis.
  4. Return updated IncidentState with `raw_logs`, `similar_incidents`,
     and `root_cause` populated.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import chromadb
from chromadb.utils import embedding_functions
from langchain_core.messages import HumanMessage, SystemMessage

from app.state.incident_state import IncidentState
from app.tools.k8s_tools import get_pod_logs as _get_pod_logs
from app.config import get_llm

logger = logging.getLogger(__name__)

# ── ChromaDB Setup ────────────────────────────────────────────────────────────

_CHROMA_DIR = os.getenv("CHROMA_PERSIST_DIR", "./data/knowledge_base")
_COLLECTION_NAME = "incident_memory"

_chroma_client = chromadb.PersistentClient(path=_CHROMA_DIR)
_embed_fn = embedding_functions.SentenceTransformerEmbeddingFunction(
    model_name="all-MiniLM-L6-v2"
)

try:
    _collection = _chroma_client.get_or_create_collection(
        name=_COLLECTION_NAME,
        embedding_function=_embed_fn,
        metadata={"hnsw:space": "cosine"},
    )
    logger.info(
        "ChromaDB collection '%s' ready (%d documents).",
        _COLLECTION_NAME,
        _collection.count(),
    )
except Exception as exc:
    logger.error("Failed to initialise ChromaDB: %s", exc)
    _collection = None

# ── System Prompt ─────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """\
You are an expert Site Reliability Engineer (SRE) specialising in Kubernetes diagnostics.

Given:
- The pod name, namespace, and error code from an alert.
- Recent pod logs.
- (Optionally) a list of similar past incidents and how they were resolved.

Your task:
1. Analyse the logs for the most likely root cause.
2. If similar incidents are provided, note whether this looks like a repeat issue.
3. Return a concise root-cause statement (2–4 sentences max).

Be specific: mention exact log patterns, error messages, or resource metrics that support your conclusion.
Do NOT propose a fix — that is handled by the planner.
"""


# ── Node Function ─────────────────────────────────────────────────────────────


def diagnose(state: IncidentState) -> dict[str, Any]:
    """
    LangGraph node.  Enriches state with raw_logs, similar_incidents, root_cause.
    """
    pod_name = state["pod_name"]
    namespace = state.get("namespace", "default")
    error_code = state.get("error_code", "Unknown")

    logger.info(
        "[diagnose] Starting diagnosis for pod=%s namespace=%s error=%s",
        pod_name, namespace, error_code,
    )

    # ── 1. Fetch pod logs ────────────────────────────────────────────────────
    raw_logs: str = _get_pod_logs.invoke(
        {"pod_name": pod_name, "namespace": namespace, "since_seconds": 300}
    )
    logger.debug("[diagnose] Fetched %d chars of logs.", len(raw_logs))

    # ── 2. Query ChromaDB for similar incidents ───────────────────────────────
    similar_incidents: list[dict] = []
    if _collection and _collection.count() > 0:
        query_text = f"error_code={error_code} pod={pod_name} logs_snippet={raw_logs[:500]}"
        results = _collection.query(
            query_texts=[query_text],
            n_results=min(3, _collection.count()),
            include=["documents", "metadatas", "distances"],
        )
        for doc, meta, dist in zip(
            results["documents"][0],
            results["metadatas"][0],
            results["distances"][0],
        ):
            similar_incidents.append(
                {
                    "summary": doc,
                    "root_cause": meta.get("root_cause", ""),
                    "fix_applied": meta.get("fix_applied", ""),
                    "similarity_score": round(1 - dist, 3),  # cosine → similarity
                }
            )
        logger.info(
            "[diagnose] Found %d similar incidents in knowledge base.",
            len(similar_incidents),
        )

    # ── 3. LLM root-cause analysis ────────────────────────────────────────────
    llm = get_llm()

    similar_text = ""
    if similar_incidents:
        items = "\n".join(
            f"  [{i+1}] Similarity={s['similarity_score']:.2f} | "
            f"Root cause: {s['root_cause']} | Fix: {s['fix_applied']}"
            for i, s in enumerate(similar_incidents)
        )
        similar_text = f"\n\n**Similar past incidents:**\n{items}"

    user_message = (
        f"**Alert details:**\n"
        f"- Pod: `{pod_name}` (namespace: `{namespace}`)\n"
        f"- Error code: `{error_code}`\n\n"
        f"**Recent pod logs (last 5 minutes):**\n```\n{raw_logs[:3000]}\n```"
        f"{similar_text}"
    )

    response = llm.invoke(
        [SystemMessage(content=_SYSTEM_PROMPT), HumanMessage(content=user_message)]
    )
    root_cause: str = response.content.strip()
    logger.info("[diagnose] Root cause: %s", root_cause[:200])

    return {
        "raw_logs": raw_logs,
        "similar_incidents": similar_incidents,
        "root_cause": root_cause,
    }
