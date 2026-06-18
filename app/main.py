"""
app/main.py

FastAPI entry point for the Self-Healing DevOps Agent.

Endpoints:
  POST /webhook/prometheus   — Receives Prometheus Alertmanager payloads
  POST /webhook/datadog      — Receives Datadog monitor webhooks
  GET  /approve/{alert_id}   — HITL approval callback (linked from Slack)
  GET  /reject/{alert_id}    — HITL rejection callback (linked from Slack)
  GET  /status/{alert_id}    — Check current incident status
  GET  /health               — Liveness probe for K8s
"""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import API_BASE_URL, LOG_LEVEL
from app.graph.workflow import resume_incident, start_incident
from app.state.incident_state import IncidentState
from app.tools.alert_parser import AlertPayload, parse_datadog, parse_prometheus

logger = logging.getLogger(__name__)

# ── In-memory incident registry ───────────────────────────────────────────────
# Maps alert_id → IncidentState snapshot for status queries.
# In production, replace with Redis.
_incidents: dict[str, dict] = {}


# ── App Lifecycle ─────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🚀 Self-Healing DevOps Agent starting up...")
    yield
    logger.info("👋 Self-Healing DevOps Agent shutting down.")


# ── FastAPI App ───────────────────────────────────────────────────────────────


app = FastAPI(
    title="Self-Healing DevOps Agent",
    description=(
        "An AI-powered agent that ingests infrastructure alerts, "
        "diagnoses root causes, seeks human approval, and autonomously "
        "remediates Kubernetes workloads."
    ),
    version="1.0.0",
    lifespan=lifespan,
)


# ── Health Check ──────────────────────────────────────────────────────────────


@app.get("/health", tags=["Observability"])
async def health() -> dict:
    """Kubernetes liveness / readiness probe."""
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


# ── Webhook Endpoints ─────────────────────────────────────────────────────────


@app.post("/webhook/prometheus", tags=["Webhooks"])
async def webhook_prometheus(request: Request) -> JSONResponse:
    """
    Receive Prometheus Alertmanager webhooks.

    Alertmanager may batch multiple alerts in a single POST.
    Each firing alert becomes a separate incident run.
    """
    payload: dict = await request.json()
    logger.info("[webhook/prometheus] Received payload with %d alerts", len(payload.get("alerts", [])))

    alert_list: list[AlertPayload] = parse_prometheus(payload)
    if not alert_list:
        return JSONResponse({"status": "ignored", "reason": "No firing alerts in payload"})

    started = []
    for alert in alert_list:
        alert_id = str(uuid.uuid4())
        initial_state = _build_initial_state(alert, alert_id)
        _incidents[alert_id] = {"status": "running", "state": initial_state}

        # Fire-and-forget: run graph in background thread so webhook returns fast
        import asyncio
        asyncio.create_task(_run_graph(alert_id, initial_state))
        started.append(alert_id)
        logger.info("[webhook/prometheus] Started incident %s for pod=%s", alert_id, alert.pod_name)

    return JSONResponse({"status": "accepted", "alert_ids": started}, status_code=202)


@app.post("/webhook/datadog", tags=["Webhooks"])
async def webhook_datadog(request: Request) -> JSONResponse:
    """
    Receive Datadog monitor webhooks.

    Datadog sends one alert per POST.
    """
    payload: dict = await request.json()
    logger.info("[webhook/datadog] Received payload")

    alert = parse_datadog(payload)
    alert_id = str(uuid.uuid4())
    initial_state = _build_initial_state(alert, alert_id)
    _incidents[alert_id] = {"status": "running", "state": initial_state}

    import asyncio
    asyncio.create_task(_run_graph(alert_id, initial_state))
    logger.info("[webhook/datadog] Started incident %s for pod=%s", alert_id, alert.pod_name)

    return JSONResponse({"status": "accepted", "alert_id": alert_id}, status_code=202)


# ── HITL Approval Callbacks ───────────────────────────────────────────────────


@app.get("/approve/{alert_id}", tags=["HITL"], response_class=HTMLResponse)
async def approve_incident(alert_id: str) -> HTMLResponse:
    """
    Human-in-the-loop approval endpoint.
    Called when the operator clicks the Approve link in the Slack message.
    """
    if alert_id not in _incidents:
        raise HTTPException(status_code=404, detail=f"Incident {alert_id} not found.")

    incident = _incidents[alert_id]
    if incident.get("status") != "awaiting_approval":
        return HTMLResponse(_decision_page("⚠️", "Already Decided",
            f"Incident <code>{alert_id}</code> has already been processed.", "#f59e0b"))

    logger.info("[/approve] Operator approved incident %s", alert_id)
    incident["status"] = "approved"

    import asyncio
    asyncio.create_task(_resume_graph(alert_id, "approved"))

    return HTMLResponse(_decision_page("✅", "Approved!",
        f"Incident <code>{alert_id}</code> approved. Remediation is running.", "#10b981"))


@app.get("/reject/{alert_id}", tags=["HITL"], response_class=HTMLResponse)
async def reject_incident(alert_id: str) -> HTMLResponse:
    """
    Human-in-the-loop rejection endpoint.
    Called when the operator clicks the Reject link in the Slack message.
    """
    if alert_id not in _incidents:
        raise HTTPException(status_code=404, detail=f"Incident {alert_id} not found.")

    incident = _incidents[alert_id]
    if incident.get("status") != "awaiting_approval":
        return HTMLResponse(_decision_page("⚠️", "Already Decided",
            f"Incident <code>{alert_id}</code> has already been processed.", "#f59e0b"))

    logger.info("[/reject] Operator rejected incident %s", alert_id)
    incident["status"] = "rejected"

    import asyncio
    asyncio.create_task(_resume_graph(alert_id, "rejected"))

    return HTMLResponse(_decision_page("🚫", "Rejected",
        f"Incident <code>{alert_id}</code> rejected. No changes will be applied.", "#ef4444"))


# ── Status Endpoint ───────────────────────────────────────────────────────────


@app.get("/status/{alert_id}", tags=["Observability"])
async def get_status(alert_id: str) -> dict:
    """Return the current status of an incident."""
    if alert_id not in _incidents:
        raise HTTPException(status_code=404, detail=f"Incident {alert_id} not found.")
    incident = _incidents[alert_id]
    return {
        "alert_id": alert_id,
        "status": incident.get("status"),
        "pod_name": incident.get("state", {}).get("pod_name"),
        "namespace": incident.get("state", {}).get("namespace"),
        "error_code": incident.get("state", {}).get("error_code"),
        "execution_result": incident.get("state", {}).get("execution_result"),
    }


@app.get("/incidents", tags=["Observability"])
async def list_incidents() -> dict:
    """List all tracked incidents and their statuses."""
    return {
        "total": len(_incidents),
        "incidents": [
            {
                "alert_id": aid,
                "status": inc.get("status"),
                "pod_name": inc.get("state", {}).get("pod_name"),
                "error_code": inc.get("state", {}).get("error_code"),
            }
            for aid, inc in _incidents.items()
        ],
    }


# ── Background Helpers ────────────────────────────────────────────────────────


async def _run_graph(alert_id: str, initial_state: IncidentState) -> None:
    """
    Run the LangGraph workflow in a background task.
    Updates _incidents when the graph pauses at HITL or completes.
    """
    import asyncio

    try:
        # Run the (sync) graph in a thread pool so we don't block the event loop
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, start_incident, initial_state)

        # Graph paused at HITL interrupt
        if _incidents[alert_id]["status"] == "running":
            _incidents[alert_id]["status"] = "awaiting_approval"
            _incidents[alert_id]["state"].update(result or {})
            logger.info("[graph_task] Incident %s paused — awaiting approval", alert_id)

    except Exception as exc:
        logger.exception("[graph_task] Incident %s failed: %s", alert_id, exc)
        _incidents[alert_id]["status"] = "error"


async def _resume_graph(alert_id: str, decision: str) -> None:
    """Resume a paused graph with the human decision."""
    import asyncio

    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None, resume_incident, alert_id, decision
        )
        _incidents[alert_id]["status"] = "completed"
        _incidents[alert_id]["state"].update(result or {})
        logger.info("[graph_task] Incident %s completed after %s", alert_id, decision)

    except Exception as exc:
        logger.exception("[graph_task] Incident %s resume failed: %s", alert_id, exc)
        _incidents[alert_id]["status"] = "error"


# ── Internal Helpers ──────────────────────────────────────────────────────────


def _build_initial_state(alert: AlertPayload, alert_id: str) -> IncidentState:
    """Construct the initial IncidentState from a parsed alert."""
    return IncidentState(
        alert_id=alert_id,
        alert_source=alert.alert_source,
        alert_name=alert.alert_name,
        severity=alert.severity,
        pod_name=alert.pod_name,
        namespace=alert.namespace,
        deployment_name=alert.deployment_name,
        error_code=alert.error_code,
        raw_alert=alert.raw_alert,
        approval_status="pending",
        created_at=datetime.now(timezone.utc).isoformat(),
    )


def _decision_page(icon: str, title: str, message: str, color: str) -> str:
    """Generate a simple HTML confirmation page for the HITL callbacks."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title} — Self-Healing DevOps Agent</title>
  <style>
    * {{ margin: 0; padding: 0; box-sizing: border-box; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
      background: #0f172a;
      display: flex; align-items: center; justify-content: center;
      min-height: 100vh; color: #f1f5f9;
    }}
    .card {{
      background: #1e293b;
      border: 1px solid #334155;
      border-top: 4px solid {color};
      border-radius: 12px;
      padding: 2.5rem 3rem;
      max-width: 480px;
      text-align: center;
      box-shadow: 0 25px 50px rgba(0,0,0,0.5);
    }}
    .icon {{ font-size: 3.5rem; margin-bottom: 1rem; }}
    h1 {{ font-size: 1.5rem; font-weight: 700; margin-bottom: 0.75rem; color: {color}; }}
    p {{ color: #94a3b8; line-height: 1.6; }}
    code {{ background: #0f172a; padding: 2px 6px; border-radius: 4px;
            font-family: monospace; color: #7dd3fc; }}
    .badge {{
      display: inline-block; margin-top: 1.5rem;
      background: #0f172a; border: 1px solid #334155;
      border-radius: 99px; padding: 4px 12px;
      font-size: 0.75rem; color: #64748b;
    }}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">{icon}</div>
    <h1>{title}</h1>
    <p>{message}</p>
    <div class="badge">🤖 Self-Healing DevOps Agent</div>
  </div>
</body>
</html>"""
