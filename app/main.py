"""
app/main.py

FastAPI entry point for the Self-Healing DevOps Agent.

Endpoints:
  GET  /                     — Live monitoring dashboard (HTML)
  POST /webhook/prometheus   — Receives Prometheus Alertmanager payloads
  POST /webhook/datadog      — Receives Datadog monitor webhooks
  GET  /approve/{alert_id}   — HITL approval callback (linked from Slack)
  GET  /reject/{alert_id}    — HITL rejection callback (linked from Slack)
  GET  /status/{alert_id}    — Check current incident status
  GET  /incidents            — List all incidents (used by dashboard)
  GET  /health               — Liveness probe for K8s
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import API_BASE_URL, LOG_LEVEL
from app.graph.workflow import resume_incident, start_incident
from app.services.redis_service import get_incident_store
from app.state.incident_state import IncidentState
from app.tools.alert_parser import AlertPayload, parse_datadog, parse_prometheus

logger = logging.getLogger(__name__)

# ── Incident Store ────────────────────────────────────────────────────────────
# Auto-selects Redis (persistent) when REDIS_URL is set, else in-memory dict.
_store = get_incident_store()


# ── Dashboard HTML ────────────────────────────────────────────────────────────

_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Self-Healing DevOps Agent — Dashboard</title>
  <meta name="description" content="Real-time monitoring dashboard for the Self-Healing DevOps Agent. Track Kubernetes incidents, AI diagnostics, and remediation status.">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg:          #020617;
      --surface:     #0f172a;
      --surface-2:   #1e293b;
      --border:      rgba(99,102,241,0.15);
      --border-h:    rgba(99,102,241,0.4);
      --accent-1:    #6366f1;
      --accent-2:    #8b5cf6;
      --t1: #f1f5f9; --t2: #94a3b8; --t3: #64748b;
      --blue:    #3b82f6;
      --amber:   #f59e0b;
      --emerald: #10b981;
      --red:     #ef4444;
      --radius:  12px; --radius-sm: 8px;
      --shadow:  0 4px 32px rgba(0,0,0,.45);
    }
    *{margin:0;padding:0;box-sizing:border-box}
    body{font-family:'Inter',system-ui,sans-serif;background:var(--bg);color:var(--t1);min-height:100vh;line-height:1.6}
    ::-webkit-scrollbar{width:5px}
    ::-webkit-scrollbar-track{background:var(--surface)}
    ::-webkit-scrollbar-thumb{background:var(--accent-1);border-radius:3px}

    /* ── Nav ── */
    nav{position:sticky;top:0;z-index:100;display:flex;align-items:center;justify-content:space-between;
        padding:0 2rem;height:64px;background:rgba(2,6,23,.88);backdrop-filter:blur(20px);
        border-bottom:1px solid var(--border)}
    .nav-brand{display:flex;align-items:center;gap:12px}
    .nav-logo{width:36px;height:36px;background:linear-gradient(135deg,var(--accent-1),var(--accent-2));
              border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:1.1rem}
    .nav-title{font-weight:700;font-size:1.05rem}
    .nav-sub{font-size:.72rem;color:var(--t3)}
    .nav-right{display:flex;align-items:center;gap:1.5rem}
    .live-pill{display:flex;align-items:center;gap:6px;font-size:.78rem;color:var(--t2)}
    .live-dot{width:8px;height:8px;background:var(--emerald);border-radius:50%;
              animation:pdot 2s ease-in-out infinite}
    @keyframes pdot{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.4;transform:scale(.75)}}
    .ts{font-size:.72rem;color:var(--t3)}
    .api-link{font-size:.75rem;color:var(--t3);text-decoration:none;border:1px solid var(--border);
              padding:4px 10px;border-radius:6px;transition:border-color .2s,color .2s}
    .api-link:hover{border-color:var(--border-h);color:var(--t1)}

    /* ── Layout ── */
    main{max-width:1280px;margin:0 auto;padding:2rem}

    /* ── Stats ── */
    .stats{display:grid;grid-template-columns:repeat(5,1fr);gap:1rem;margin-bottom:2rem}
    @media(max-width:900px){.stats{grid-template-columns:repeat(3,1fr)}}
    @media(max-width:560px){.stats{grid-template-columns:repeat(2,1fr)}}
    .stat{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);
          padding:1.25rem;transition:border-color .2s,transform .2s;cursor:default}
    .stat:hover{border-color:var(--border-h);transform:translateY(-2px)}
    .stat-icon{font-size:1.4rem;margin-bottom:.5rem}
    .stat-val{font-size:2rem;font-weight:800;line-height:1;margin-bottom:.2rem;
              background:linear-gradient(135deg,var(--accent-1),var(--accent-2));
              -webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text}
    .stat.blue  .stat-val{background:linear-gradient(135deg,#3b82f6,#06b6d4);-webkit-background-clip:text;background-clip:text}
    .stat.amber .stat-val{background:linear-gradient(135deg,#f59e0b,#ef4444);-webkit-background-clip:text;background-clip:text}
    .stat.green .stat-val{background:linear-gradient(135deg,#10b981,#06b6d4);-webkit-background-clip:text;background-clip:text}
    .stat.red   .stat-val{background:linear-gradient(135deg,#ef4444,#f97316);-webkit-background-clip:text;background-clip:text}
    .stat-lbl{font-size:.72rem;color:var(--t3);font-weight:500;text-transform:uppercase;letter-spacing:.05em}

    /* ── Section header ── */
    .sec-hdr{display:flex;align-items:center;justify-content:space-between;margin-bottom:1.25rem}
    h1.sec-title{font-size:1rem;font-weight:600;display:flex;align-items:center;gap:8px}
    .count-pill{background:rgba(99,102,241,.15);color:var(--accent-1);
                font-size:.68rem;font-weight:700;padding:2px 9px;border-radius:99px;
                border:1px solid rgba(99,102,241,.3)}

    /* ── Divider ── */
    .divider{height:1px;background:linear-gradient(90deg,transparent,var(--accent-1),transparent);
             margin:1.75rem 0;opacity:.25}

    /* ── Incident cards ── */
    .grid{display:flex;flex-direction:column;gap:1rem}
    .card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);
          padding:1.5rem;transition:border-color .2s,transform .15s;
          animation:slideIn .3s ease}
    @keyframes slideIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:translateY(0)}}
    .card:hover{border-color:var(--border-h);transform:translateY(-1px)}
    .card.awaiting{border-color:rgba(245,158,11,.35);
                   box-shadow:0 0 0 1px rgba(245,158,11,.08),inset 0 0 40px rgba(245,158,11,.025)}

    .card-hdr{display:flex;align-items:flex-start;justify-content:space-between;gap:1rem;margin-bottom:1rem}
    .card-title-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:5px}
    .card-name{font-size:1rem;font-weight:600}
    .card-id{font-family:'JetBrains Mono',monospace;font-size:.68rem;color:var(--t3);
             background:var(--surface-2);padding:2px 7px;border-radius:4px}
    .ts-col{text-align:right;flex-shrink:0}

    /* ── Badges ── */
    .badge{display:inline-flex;align-items:center;gap:5px;font-size:.68rem;font-weight:700;
           letter-spacing:.04em;text-transform:uppercase;padding:3px 10px;border-radius:99px;border:1px solid}
    .bdot{width:6px;height:6px;border-radius:50%}
    .b-running         {color:#60a5fa;background:rgba(59,130,246,.1);border-color:rgba(59,130,246,.3)}
    .b-running         .bdot{background:#60a5fa;animation:pdot 1.5s ease-in-out infinite}
    .b-awaiting_approval{color:#fbbf24;background:rgba(245,158,11,.1);border-color:rgba(245,158,11,.3)}
    .b-awaiting_approval .bdot{background:#fbbf24;animation:pdot 1s ease-in-out infinite}
    .b-approved,.b-completed{color:#34d399;background:rgba(16,185,129,.1);border-color:rgba(16,185,129,.3)}
    .b-approved .bdot,.b-completed .bdot{background:#34d399}
    .b-rejected{color:#9ca3af;background:rgba(107,114,128,.1);border-color:rgba(107,114,128,.3)}
    .b-rejected .bdot{background:#9ca3af}
    .b-error{color:#f87171;background:rgba(239,68,68,.1);border-color:rgba(239,68,68,.3)}
    .b-error .bdot{background:#f87171;animation:pdot .8s ease-in-out infinite}

    .sev{font-size:.63rem;font-weight:700;letter-spacing:.05em;text-transform:uppercase;padding:2px 7px;border-radius:4px}
    .sev-critical{background:rgba(239,68,68,.15);color:#f87171}
    .sev-warning{background:rgba(245,158,11,.15);color:#fbbf24}
    .sev-info{background:rgba(59,130,246,.15);color:#60a5fa}

    /* ── Metadata grid ── */
    .meta{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:.75rem;margin-bottom:1rem}
    .meta-item{display:flex;flex-direction:column;gap:2px}
    .mlbl{font-size:.66rem;color:var(--t3);text-transform:uppercase;letter-spacing:.05em;font-weight:500}
    .mval{font-size:.83rem;color:var(--t2);font-weight:500;font-family:'JetBrains Mono',monospace}

    /* ── Proposed fix ── */
    .fix-box{background:var(--surface-2);border:1px solid var(--border);border-radius:var(--radius-sm);
             padding:.7rem 1rem;margin-bottom:1rem;display:flex;align-items:center;gap:.75rem;flex-wrap:wrap}
    .fix-lbl{font-size:.66rem;color:var(--t3);text-transform:uppercase;letter-spacing:.05em;white-space:nowrap}
    .fix-action{font-size:.85rem;color:var(--t1);font-weight:600}
    .fix-rationale{font-size:.78rem;color:var(--t2);flex:1}
    .conf-wrap{display:flex;align-items:center;gap:6px;white-space:nowrap}
    .conf-bar{width:56px;height:4px;background:var(--surface);border-radius:2px;overflow:hidden}
    .conf-fill{height:100%;background:linear-gradient(90deg,var(--accent-1),var(--accent-2));transition:width .5s}
    .conf-pct{font-size:.7rem;color:var(--t3)}

    /* ── Execution result ── */
    .exec-result{background:rgba(16,185,129,.05);border:1px solid rgba(16,185,129,.15);
                 border-radius:var(--radius-sm);padding:.6rem .875rem;
                 font-size:.8rem;color:var(--t2);margin-bottom:.75rem}
    .exec-result.bad{background:rgba(239,68,68,.05);border-color:rgba(239,68,68,.15)}

    /* ── Action buttons ── */
    .actions{display:flex;gap:.75rem;flex-wrap:wrap}
    .btn{display:inline-flex;align-items:center;gap:6px;padding:.5rem 1.25rem;
         border-radius:var(--radius-sm);font-size:.83rem;font-weight:600;
         text-decoration:none;transition:all .2s;border:none;cursor:pointer;font-family:inherit}
    .btn-approve{background:linear-gradient(135deg,#059669,#10b981);color:#fff;
                 box-shadow:0 2px 12px rgba(16,185,129,.3)}
    .btn-approve:hover{box-shadow:0 4px 20px rgba(16,185,129,.5);transform:translateY(-1px)}
    .btn-reject{background:rgba(239,68,68,.1);color:#f87171;border:1px solid rgba(239,68,68,.3)}
    .btn-reject:hover{background:rgba(239,68,68,.2);transform:translateY(-1px)}

    /* ── Footer timestamps ── */
    .card-footer{margin-top:.75rem;display:flex;gap:1rem;flex-wrap:wrap}
    .ft{font-size:.69rem;color:var(--t3)}

    /* ── Empty / loading ── */
    .empty{text-align:center;padding:4rem 2rem;color:var(--t3)}
    .empty-icon{font-size:2.5rem;margin-bottom:.75rem;opacity:.45}
    .empty-title{font-size:.95rem;font-weight:600;color:var(--t2);margin-bottom:.35rem}
    .empty-sub{font-size:.82rem}

    /* ── Toast ── */
    #toast{position:fixed;bottom:2rem;right:2rem;background:var(--surface-2);border:1px solid var(--border);
           border-radius:var(--radius-sm);padding:.7rem 1.2rem;font-size:.83rem;color:var(--t1);
           box-shadow:var(--shadow);transform:translateY(80px);opacity:0;transition:all .3s;z-index:999}
    #toast.show{transform:translateY(0);opacity:1}

    /* ── Spinner ── */
    .spin{display:inline-block;width:13px;height:13px;border:2px solid rgba(255,255,255,.2);
          border-top-color:#fff;border-radius:50%;animation:spin .6s linear infinite}
    @keyframes spin{to{transform:rotate(360deg)}}
  </style>
</head>
<body>

<nav>
  <div class="nav-brand">
    <div class="nav-logo">🤖</div>
    <div>
      <div class="nav-title">Self-Healing DevOps Agent</div>
      <div class="nav-sub">AI-Powered Infrastructure Remediation</div>
    </div>
  </div>
  <div class="nav-right">
    <div class="live-pill"><div class="live-dot"></div>Live</div>
    <div class="ts" id="lastUpdated">–</div>
    <a href="/docs" class="api-link">API Docs ↗</a>
  </div>
</nav>

<main>
  <!-- Stats -->
  <div class="stats">
    <div class="stat">
      <div class="stat-icon">📋</div>
      <div class="stat-val" id="sTotal">–</div>
      <div class="stat-lbl">Total Incidents</div>
    </div>
    <div class="stat blue">
      <div class="stat-icon">⚙️</div>
      <div class="stat-val" id="sRunning">–</div>
      <div class="stat-lbl">Running</div>
    </div>
    <div class="stat amber">
      <div class="stat-icon">⚡</div>
      <div class="stat-val" id="sAwaiting">–</div>
      <div class="stat-lbl">Awaiting Approval</div>
    </div>
    <div class="stat green">
      <div class="stat-icon">✅</div>
      <div class="stat-val" id="sCompleted">–</div>
      <div class="stat-lbl">Completed</div>
    </div>
    <div class="stat red">
      <div class="stat-icon">❌</div>
      <div class="stat-val" id="sFailed">–</div>
      <div class="stat-lbl">Errored / Rejected</div>
    </div>
  </div>

  <div class="divider"></div>

  <div class="sec-hdr">
    <h1 class="sec-title">🔍 Incidents <span class="count-pill" id="incCount">0</span></h1>
  </div>
  <div class="grid" id="incGrid">
    <div class="empty"><div class="spin"></div><div style="margin-top:.75rem;font-size:.82rem">Loading…</div></div>
  </div>
</main>

<div id="toast"></div>

<script>
const ACTION_LABELS = {
  restart_pod:      '🔄 Restart Pod',
  scale_deployment: '📈 Scale Deployment',
  no_action:        '⏸ No Action',
};

function esc(s){ return s==null?'':String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;') }

function timeAgo(iso){
  if(!iso) return '—';
  const d=new Date(iso), diff=(Date.now()-d)/1000;
  if(diff<60)  return Math.floor(diff)+'s ago';
  if(diff<3600)return Math.floor(diff/60)+'m ago';
  if(diff<86400)return Math.floor(diff/3600)+'h ago';
  return d.toLocaleDateString();
}

function badge(status){
  const labels={running:'⚙️ Running',awaiting_approval:'⚡ Awaiting Approval',
    approved:'✅ Approved',completed:'✅ Completed',rejected:'🚫 Rejected',error:'❌ Error'};
  return `<span class="badge b-${status}"><span class="bdot"></span>${labels[status]||esc(status)}</span>`;
}

function sev(s){
  if(!s) return '';
  return `<span class="sev sev-${s}">${s.toUpperCase()}</span>`;
}

function card(inc){
  const fix = inc.proposed_fix || {};
  const action = fix.action || null;
  const conf   = fix.confidence ?? null;
  const rat    = fix.rationale  || '';
  const awaiting = inc.status === 'awaiting_approval';
  const hasResult = !!inc.execution_result;
  const bad = hasResult && inc.execution_success === false;

  return `<div class="card ${awaiting?'awaiting':''}">
    <div class="card-hdr">
      <div>
        <div class="card-title-row">
          ${badge(inc.status)}
          ${sev(inc.severity)}
          <span class="card-name">${esc(inc.alert_name||inc.error_code||'Incident')}</span>
        </div>
        <span class="card-id">${esc(inc.alert_id)}</span>
      </div>
      <div class="ts-col">
        <div class="ft">Created ${timeAgo(inc.created_at)}</div>
        ${inc.resolved_at?`<div class="ft">Resolved ${timeAgo(inc.resolved_at)}</div>`:''}
      </div>
    </div>

    <div class="meta">
      <div class="meta-item"><div class="mlbl">Pod</div><div class="mval">${esc(inc.pod_name||'—')}</div></div>
      <div class="meta-item"><div class="mlbl">Namespace</div><div class="mval">${esc(inc.namespace||'—')}</div></div>
      <div class="meta-item"><div class="mlbl">Error</div><div class="mval" style="color:#f87171">${esc(inc.error_code||'—')}</div></div>
      ${inc.alert_source?`<div class="meta-item"><div class="mlbl">Source</div><div class="mval">${esc(inc.alert_source)}</div></div>`:''}
    </div>

    ${action?`<div class="fix-box">
      <span class="fix-lbl">Proposed Fix</span>
      <span class="fix-action">${ACTION_LABELS[action]||esc(action)}</span>
      ${rat?`<span class="fix-rationale">${esc(rat)}</span>`:''}
      ${conf!==null?`<div class="conf-wrap">
        <div class="conf-bar"><div class="conf-fill" style="width:${Math.round(conf*100)}%"></div></div>
        <span class="conf-pct">${Math.round(conf*100)}%</span>
      </div>`:''}
    </div>`:''}

    ${hasResult?`<div class="exec-result ${bad?'bad':''}">
      ${esc(inc.execution_result)}
    </div>`:''}

    ${awaiting?`<div class="actions">
      <a href="/approve/${esc(inc.alert_id)}" class="btn btn-approve" id="approve-${esc(inc.alert_id)}"
         onclick="doAction(event,'approve','${esc(inc.alert_id)}')">✅ Approve Remediation</a>
      <a href="/reject/${esc(inc.alert_id)}"  class="btn btn-reject"  id="reject-${esc(inc.alert_id)}"
         onclick="doAction(event,'reject','${esc(inc.alert_id)}')">❌ Reject</a>
    </div>`:''}
  </div>`;
}

function toast(msg){
  const t=document.getElementById('toast');
  t.textContent=msg; t.classList.add('show');
  clearTimeout(t._t); t._t=setTimeout(()=>t.classList.remove('show'),3000);
}

async function doAction(e,type,id){
  e.preventDefault();
  const btn=document.getElementById(`${type}-${id}`);
  if(btn){ btn.innerHTML='<span class="spin"></span> Processing…'; btn.style.pointerEvents='none'; }
  try{
    await fetch(`/${type}/${id}`);
    toast(type==='approve'?'✅ Remediation approved!':'🚫 Incident rejected.');
    setTimeout(refresh,1200);
  } catch(_){
    toast('❌ Request failed — please try again.');
    if(btn){ btn.style.pointerEvents=''; }
  }
}

async function refresh(){
  try{
    const r=await fetch('/incidents'), d=await r.json();
    const incs=d.incidents||[];

    // Stats
    const c={running:0,awaiting_approval:0,completed:0,error:0,rejected:0};
    incs.forEach(i=>{ if(i.status in c) c[i.status]++; else if(i.status==='approved') c.completed++; });
    document.getElementById('sTotal').textContent   = d.total??0;
    document.getElementById('sRunning').textContent  = c.running;
    document.getElementById('sAwaiting').textContent = c.awaiting_approval;
    document.getElementById('sCompleted').textContent= c.completed;
    document.getElementById('sFailed').textContent   = c.error+c.rejected;
    document.getElementById('incCount').textContent  = incs.length;
    document.getElementById('lastUpdated').textContent='Updated '+new Date().toLocaleTimeString();

    const grid=document.getElementById('incGrid');
    if(!incs.length){
      grid.innerHTML=`<div class="empty">
        <div class="empty-icon">🛡️</div>
        <div class="empty-title">All Systems Operational</div>
        <div class="empty-sub">No incidents detected. The agent is monitoring your infrastructure.</div>
      </div>`;
      return;
    }
    const ord={awaiting_approval:0,running:1,error:2,completed:3,rejected:4,approved:5};
    incs.sort((a,b)=>(ord[a.status]??9)-(ord[b.status]??9));
    grid.innerHTML=incs.map(card).join('');
  } catch(err){ console.error('Dashboard refresh failed:',err); }
}

refresh();
setInterval(refresh,5000);
</script>
</body>
</html>"""


# ── App Lifecycle ─────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🚀 Self-Healing DevOps Agent starting up…  store=%s", _store.backend)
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


# ── Dashboard ─────────────────────────────────────────────────────────────────


@app.get("/", tags=["Dashboard"], response_class=HTMLResponse, include_in_schema=False)
async def dashboard() -> HTMLResponse:
    """Live monitoring dashboard — auto-refreshes every 5 seconds."""
    return HTMLResponse(_DASHBOARD_HTML)


# ── Health Check ──────────────────────────────────────────────────────────────


@app.get("/health", tags=["Observability"])
async def health() -> dict:
    """Kubernetes liveness / readiness probe."""
    return {
        "status": "ok",
        "store": _store.backend,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ── Webhook Endpoints ─────────────────────────────────────────────────────────


@app.post("/webhook/prometheus", tags=["Webhooks"])
async def webhook_prometheus(request: Request) -> JSONResponse:
    """
    Receive Prometheus Alertmanager webhooks.

    Alertmanager may batch multiple alerts in a single POST.
    Each firing alert becomes a separate incident run.
    """
    payload: dict = await request.json()
    logger.info(
        "[webhook/prometheus] Received payload with %d alerts",
        len(payload.get("alerts", [])),
    )

    alert_list: list[AlertPayload] = parse_prometheus(payload)
    if not alert_list:
        return JSONResponse({"status": "ignored", "reason": "No firing alerts in payload"})

    started = []
    for alert in alert_list:
        alert_id = str(uuid.uuid4())
        initial_state = _build_initial_state(alert, alert_id)
        _store.set(alert_id, {"status": "running", "state": dict(initial_state)})
        asyncio.create_task(_run_graph(alert_id, initial_state))
        started.append(alert_id)
        logger.info(
            "[webhook/prometheus] Started incident %s for pod=%s",
            alert_id, alert.pod_name,
        )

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
    _store.set(alert_id, {"status": "running", "state": dict(initial_state)})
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
    if alert_id not in _store:
        raise HTTPException(status_code=404, detail=f"Incident {alert_id} not found.")

    incident = _store.get(alert_id)
    if incident.get("status") != "awaiting_approval":
        return HTMLResponse(_decision_page(
            "⚠️", "Already Decided",
            f"Incident <code>{alert_id}</code> has already been processed.", "#f59e0b",
        ))

    logger.info("[/approve] Operator approved incident %s", alert_id)
    _store.update_status(alert_id, "approved")
    asyncio.create_task(_resume_graph(alert_id, "approved"))

    return HTMLResponse(_decision_page(
        "✅", "Approved!",
        f"Incident <code>{alert_id}</code> approved. Remediation is running.", "#10b981",
    ))


@app.get("/reject/{alert_id}", tags=["HITL"], response_class=HTMLResponse)
async def reject_incident(alert_id: str) -> HTMLResponse:
    """
    Human-in-the-loop rejection endpoint.
    Called when the operator clicks the Reject link in the Slack message.
    """
    if alert_id not in _store:
        raise HTTPException(status_code=404, detail=f"Incident {alert_id} not found.")

    incident = _store.get(alert_id)
    if incident.get("status") != "awaiting_approval":
        return HTMLResponse(_decision_page(
            "⚠️", "Already Decided",
            f"Incident <code>{alert_id}</code> has already been processed.", "#f59e0b",
        ))

    logger.info("[/reject] Operator rejected incident %s", alert_id)
    _store.update_status(alert_id, "rejected")
    asyncio.create_task(_resume_graph(alert_id, "rejected"))

    return HTMLResponse(_decision_page(
        "🚫", "Rejected",
        f"Incident <code>{alert_id}</code> rejected. No changes will be applied.", "#ef4444",
    ))


# ── Status Endpoints ──────────────────────────────────────────────────────────


@app.get("/status/{alert_id}", tags=["Observability"])
async def get_status(alert_id: str) -> dict:
    """Return the current status of a single incident."""
    if alert_id not in _store:
        raise HTTPException(status_code=404, detail=f"Incident {alert_id} not found.")
    inc = _store.get(alert_id)
    state = inc.get("state", {})
    return {
        "alert_id": alert_id,
        "status": inc.get("status"),
        "pod_name": state.get("pod_name"),
        "namespace": state.get("namespace"),
        "error_code": state.get("error_code"),
        "root_cause": state.get("root_cause"),
        "proposed_fix": state.get("proposed_fix"),
        "execution_result": state.get("execution_result"),
        "execution_success": state.get("execution_success"),
        "created_at": state.get("created_at"),
        "resolved_at": state.get("resolved_at"),
    }


@app.get("/incidents", tags=["Observability"])
async def list_incidents() -> dict:
    """
    List all tracked incidents with full detail for the dashboard.
    Auto-called every 5 seconds by the frontend.
    """
    all_incidents = _store.all()
    return {
        "total": len(all_incidents),
        "store": _store.backend,
        "incidents": [
            {
                "alert_id": aid,
                "status": inc.get("status"),
                "alert_name":   inc.get("state", {}).get("alert_name"),
                "alert_source": inc.get("state", {}).get("alert_source"),
                "severity":     inc.get("state", {}).get("severity"),
                "pod_name":     inc.get("state", {}).get("pod_name"),
                "namespace":    inc.get("state", {}).get("namespace"),
                "error_code":   inc.get("state", {}).get("error_code"),
                "proposed_fix": inc.get("state", {}).get("proposed_fix"),
                "execution_result":  inc.get("state", {}).get("execution_result"),
                "execution_success": inc.get("state", {}).get("execution_success"),
                "created_at":   inc.get("state", {}).get("created_at"),
                "resolved_at":  inc.get("state", {}).get("resolved_at"),
            }
            for aid, inc in all_incidents.items()
        ],
    }


# ── Background Helpers ────────────────────────────────────────────────────────


async def _run_graph(alert_id: str, initial_state: IncidentState) -> None:
    """
    Run the LangGraph workflow in a thread pool so the webhook returns fast.
    Updates the store when the graph pauses at HITL or completes.
    """
    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, start_incident, initial_state)

        # Graph paused at HITL interrupt — mark as awaiting approval
        incident = _store.get(alert_id)
        if incident and incident.get("status") == "running":
            incident["state"].update(result or {})
            incident["status"] = "awaiting_approval"
            _store.set(alert_id, incident)
            logger.info("[graph_task] Incident %s paused — awaiting approval", alert_id)

    except Exception as exc:
        logger.exception("[graph_task] Incident %s failed: %s", alert_id, exc)
        _store.update_status(alert_id, "error")


async def _resume_graph(alert_id: str, decision: str) -> None:
    """Resume a paused graph with the human's decision."""
    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, resume_incident, alert_id, decision)

        incident = _store.get(alert_id)
        if incident:
            incident["state"].update(result or {})
            incident["status"] = "completed"
            _store.set(alert_id, incident)
        logger.info("[graph_task] Incident %s completed after %s", alert_id, decision)

    except Exception as exc:
        logger.exception("[graph_task] Incident %s resume failed: %s", alert_id, exc)
        _store.update_status(alert_id, "error")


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
    .links {{ margin-top: 1.5rem; display: flex; gap: .75rem; justify-content: center; }}
    a {{ font-size: .82rem; color: #6366f1; text-decoration: none;
         border: 1px solid rgba(99,102,241,.3); padding: 6px 14px; border-radius: 6px; }}
    a:hover {{ background: rgba(99,102,241,.1); }}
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
    <div class="links">
      <a href="/">← Dashboard</a>
      <a href="/incidents">All Incidents</a>
    </div>
    <div class="badge">🤖 Self-Healing DevOps Agent</div>
  </div>
</body>
</html>"""
