# Self-Healing DevOps Agent

An AI-powered, event-driven agent that automatically detects, diagnoses, and remediates Kubernetes infrastructure failures — with human approval built in.

```text
Alert (Prometheus/Datadog)
         │
         ▼
   [FastAPI Webhook]
         │
         ▼
   [LangGraph Brain]
    ┌────┴─────┐
    │ diagnose │  ← K8s logs + ChromaDB memory + LLM
    └────┬─────┘
    ┌────▼─────┐
    │   plan   │  ← Structured remediation plan
    └────┬─────┘
    ┌────▼─────┐
    │  Human   │  ← Slack approval (pauses here)
    └────┬─────┘
    ┌────▼─────┐
    │ execute  │  ← K8s patch/restart/scale
    └──────────┘
```

---

## Features

- **Dual alert ingestion** — Prometheus Alertmanager and Datadog webhooks
- **AI Diagnosis** — LLM analyses logs + retrieves similar past incidents from vector memory
- **Smart Planning** — reuses high-confidence KB resolutions; generates new plans via LLM
- **Human-in-the-Loop** — Slack approval with one-click Approve/Reject links
- **Safe Execution** — least-privilege RBAC, pod health polling, timeout guards
- **Learning Loop** — every resolved incident is stored in ChromaDB for future recall
- **LangSmith Tracing** — every LLM reasoning step is logged for debugging

---

## Project Structure

```text
self-healing-agent/
├── app/
│   ├── agents/
│   │   ├── diagnostician.py    # Log analysis + root cause via LLM
│   │   ├── planner.py          # Remediation strategy (KB + LLM)
│   │   └── executor.py         # K8s API execution + learning loop
│   ├── graph/
│   │   └── workflow.py         # LangGraph state machine
│   ├── tools/
│   │   ├── k8s_tools.py        # Kubernetes API wrappers (LangChain tools)
│   │   └── alert_parser.py     # Prometheus + Datadog normalisation
│   ├── services/
│   │   └── slack_service.py    # Slack Block Kit messages + callbacks
│   ├── state/
│   │   └── incident_state.py   # Pydantic TypedDict for incident data
│   ├── config.py               # Env config + LLM factory
│   └── main.py                 # FastAPI entry point
├── data/
│   └── knowledge_base/         # ChromaDB vector store (auto-created)
├── tests/
│   ├── fixtures/               # Sample alert payloads
│   ├── test_alert_parser.py    # Unit tests
│   └── test_graph.py           # Agent integration tests
├── k8s/
│   ├── deployment.yaml         # K8s Deployment + Service + PVC
│   └── rbac.yaml               # Least-privilege ServiceAccount + ClusterRole
├── requirements.txt
└── pyproject.toml
```

---

## Quickstart (Local Development)

### 1. Clone & Install

```bash
git clone <your-repo-url>
cd self-healing-agent

python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt
```

### 2. Configure Environment

```bash
cp .env.example .env
# Edit .env and fill in your API keys
```

**Required keys:**

| Variable | Description |
|---|---|
| `OPENAI_API_KEY` | OpenAI API key (or set `LLM_PROVIDER=gemini/ollama`) |
| `SLACK_BOT_TOKEN` | Slack bot token (`xoxb-...`) |
| `SLACK_CHANNEL_ID` | Target Slack channel ID |
| `API_BASE_URL` | Public URL of this server (for Approve/Reject links) |

**Optional:**

| Variable | Description |
|---|---|
| `LANGCHAIN_API_KEY` | LangSmith tracing key |
| `KUBECONFIG_PATH` | Path to kubeconfig (leave blank for in-cluster) |

### 3. Run the Agent

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

API docs available at: <http://localhost:8000/docs>

### 4. Send a Test Alert

```bash
# Prometheus alert
curl -X POST http://localhost:8000/webhook/prometheus \
  -H "Content-Type: application/json" \
  -d @tests/fixtures/prometheus_alert.json

# Datadog alert
curl -X POST http://localhost:8000/webhook/datadog \
  -H "Content-Type: application/json" \
  -d @tests/fixtures/datadog_alert.json
```

### 5. Approve or Reject

Check your Slack channel for the approval message. Click **✅ Approve** or **❌ Reject**.

If Slack is not configured, the Approve/Reject URLs will be printed to the console.

---

## 🧪 Running Tests

```bash
pytest tests/ -v
```

Tests mock all external dependencies (K8s, LLM, ChromaDB, Slack) and run entirely locally.

---

## ☸️ Kubernetes Deployment

### 1. Create Secrets

```bash
kubectl create secret generic healing-agent-secrets \
  --from-literal=OPENAI_API_KEY=sk-... \
  --from-literal=SLACK_BOT_TOKEN=xoxb-... \
  --from-literal=SLACK_CHANNEL_ID=C0XXXXXXXXX \
  --from-literal=API_BASE_URL=https://your-agent.example.com \
  --from-literal=LANGCHAIN_API_KEY=ls__...
```

### 2. Apply Manifests

```bash
kubectl apply -f k8s/rbac.yaml
kubectl apply -f k8s/deployment.yaml
```

### 3. Verify RBAC

```bash
kubectl auth can-i delete pods \
  --as=system:serviceaccount:default:healing-agent
# Expected: yes

kubectl auth can-i delete namespaces \
  --as=system:serviceaccount:default:healing-agent
# Expected: no
```

### 4. Configure Alertmanager Webhook

Add to your `alertmanager.yml`:

```yaml
receivers:
  - name: self-healing-agent
    webhook_configs:
      - url: 'http://self-healing-agent.default.svc/webhook/prometheus'
        send_resolved: false
```

---

## LLM Provider Switching

Change `LLM_PROVIDER` in `.env`:

| Provider | Setup |
|---|---|
| `openai` | Set `OPENAI_API_KEY` and `OPENAI_MODEL` |
| `gemini` | Set `GOOGLE_API_KEY` and `GEMINI_MODEL` |
| `ollama` | Set `OLLAMA_BASE_URL` and `OLLAMA_MODEL` (no API key needed) |

---

## Security Notes

- **RBAC**: The agent's ServiceAccount only has `get/list/watch/delete` on pods and `get/list/patch` on deployments. No cluster-admin, no namespace creation, no secret access.
- **Secrets**: All credentials are injected via Kubernetes Secrets — never hardcoded.
- **HITL**: Every remediation requires explicit human approval before execution. The graph is cryptographically checkpointed between the plan and execute steps.

---

## Observability

| Tool | What it shows |
|---|---|
| **LangSmith** | Every LLM call, token counts, reasoning traces |
| **FastAPI /docs** | Interactive API explorer |
| **GET /incidents** | All active incidents and statuses |
| **GET /status/{id}** | Single incident detail |
| **Prometheus `/health`** | Scrape-able liveness endpoint |

---

## Architecture

```text
┌─────────────────────────────────────────────────────────┐
│                   Ingestion Layer                        │
│  Prometheus Alertmanager ──┐                            │
│  Datadog Monitor ──────────┼──▶ FastAPI Webhooks        │
└───────────────────────────────────────────┬─────────────┘
                                            │
┌───────────────────────────────────────────▼─────────────┐
│                   The Brain (LangGraph)                  │
│                                                          │
│  ┌───────────┐   ┌─────────┐   ┌──────┐   ┌──────────┐ │
│  │ diagnose  │──▶│  plan   │──▶│ HITL │──▶│ execute  │ │
│  └───────────┘   └─────────┘   └──────┘   └──────────┘ │
│        │                                       │        │
│        ▼                                       ▼        │
│  ┌───────────┐                         ┌──────────────┐ │
│  │ ChromaDB  │                         │  ChromaDB    │ │
│  │ (query)   │                         │  (upsert)    │ │
│  └───────────┘                         └──────────────┘ │
└─────────────────────────────────────────────────────────┘
                            │
┌───────────────────────────▼─────────────────────────────┐
│                  Execution Layer                          │
│           kubernetes-python-client                       │
│     restart_pod │ scale_deployment │ get_pod_status      │
└─────────────────────────────────────────────────────────┘
```
