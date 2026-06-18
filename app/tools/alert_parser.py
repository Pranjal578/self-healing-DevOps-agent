"""
app/tools/alert_parser.py

Normalises raw JSON payloads from Prometheus Alertmanager and Datadog
into a common AlertPayload Pydantic model consumed by the FastAPI layer.

Supports:
  - Prometheus Alertmanager webhook (v4 format)
  - Datadog monitor webhook
"""

from __future__ import annotations

import logging
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


# ── Shared Output Model ────────────────────────────────────────────────────────


class AlertPayload(BaseModel):
    """
    Normalised alert payload.  All downstream code works with this model —
    never with raw Prometheus/Datadog JSON directly.
    """

    alert_source: Literal["prometheus", "datadog", "manual"]
    alert_name: str
    severity: Literal["critical", "warning", "info"] = "warning"

    # Kubernetes identifiers
    pod_name: str
    namespace: str = "default"
    deployment_name: Optional[str] = None

    # Error characterisation
    error_code: str = "Unknown"

    # Original payload preserved for audit
    raw_alert: dict = Field(default_factory=dict)


# ── Prometheus Alertmanager Parser ────────────────────────────────────────────


def _extract_severity(value: str) -> Literal["critical", "warning", "info"]:
    """Map free-form severity strings to our three-tier enum."""
    v = (value or "").lower()
    if v in {"critical", "page", "high"}:
        return "critical"
    if v in {"warning", "warn", "medium"}:
        return "warning"
    return "info"


def parse_prometheus(payload: dict[str, Any]) -> list[AlertPayload]:
    """
    Parse a Prometheus Alertmanager webhook body.

    Alertmanager sends a single POST with an ``alerts`` array, so this
    function returns a *list* of AlertPayload — one per active alert.

    Expected shape:
    {
      "alerts": [
        {
          "status": "firing",
          "labels": {
            "alertname": "PodCrashLooping",
            "severity": "critical",
            "pod": "my-app-xyz",
            "namespace": "production",
            "reason": "CrashLoopBackOff"
          },
          "annotations": { ... }
        }
      ]
    }
    """
    results: list[AlertPayload] = []

    for alert in payload.get("alerts", []):
        if alert.get("status") != "firing":
            logger.debug("Skipping non-firing alert: %s", alert.get("status"))
            continue

        labels: dict = alert.get("labels", {})

        pod_name = (
            labels.get("pod")
            or labels.get("pod_name")
            or labels.get("instance", "unknown-pod")
        )
        namespace = labels.get("namespace", "default")
        error_code = (
            labels.get("reason")
            or labels.get("error_code")
            or labels.get("alertname", "Unknown")
        )
        deployment_name = labels.get("deployment") or labels.get("replicaset")

        results.append(
            AlertPayload(
                alert_source="prometheus",
                alert_name=labels.get("alertname", "UnknownAlert"),
                severity=_extract_severity(labels.get("severity", "warning")),
                pod_name=pod_name,
                namespace=namespace,
                deployment_name=deployment_name,
                error_code=error_code,
                raw_alert=alert,
            )
        )

    logger.info("Parsed %d firing Prometheus alerts from payload", len(results))
    return results


# ── Datadog Monitor Parser ─────────────────────────────────────────────────────


def parse_datadog(payload: dict[str, Any]) -> AlertPayload:
    """
    Parse a Datadog monitor webhook body.

    Datadog sends one POST per monitor transition.

    Typical shape:
    {
      "id": 12345,
      "title": "[Triggered] Pod OOMKilled in production",
      "type": "metric alert",
      "priority": 1,
      "tags": ["pod:my-app-xyz", "namespace:production", "kube_deployment:my-app"],
      "alert_transition": "Triggered",
      "alert_type": "error"
    }
    """
    tags: list[str] = payload.get("tags", [])
    tag_map: dict[str, str] = {}
    for tag in tags:
        if ":" in tag:
            k, v = tag.split(":", 1)
            tag_map[k.strip()] = v.strip()

    pod_name = tag_map.get("pod") or tag_map.get("pod_name", "unknown-pod")
    namespace = tag_map.get("namespace", "default")
    deployment_name = tag_map.get("kube_deployment") or tag_map.get("deployment")

    # Derive error code from title or type
    title: str = payload.get("title", "")
    error_code = tag_map.get("reason") or tag_map.get("error_code") or _infer_error_code(title)

    # Datadog severity: priority 1 = critical, 2 = warning, 3+ = info
    priority = int(payload.get("priority") or 2)
    if priority == 1:
        severity: Literal["critical", "warning", "info"] = "critical"
    elif priority == 2:
        severity = "warning"
    else:
        severity = "info"

    alert_name = title.lstrip("[Triggered] ").lstrip("[Recovered] ").strip() or "DatadogAlert"

    logger.info("Parsed Datadog alert: %s / pod=%s", alert_name, pod_name)
    return AlertPayload(
        alert_source="datadog",
        alert_name=alert_name,
        severity=severity,
        pod_name=pod_name,
        namespace=namespace,
        deployment_name=deployment_name,
        error_code=error_code,
        raw_alert=payload,
    )


# ── Helpers ───────────────────────────────────────────────────────────────────


_ERROR_KEYWORDS: dict[str, str] = {
    "oomkilled": "OOMKilled",
    "out of memory": "OOMKilled",
    "crashloopbackoff": "CrashLoopBackOff",
    "crash loop": "CrashLoopBackOff",
    "evicted": "Evicted",
    "imagepullbackoff": "ImagePullBackOff",
    "pending": "Pending",
    "high memory": "HighMemoryUsage",
    "high cpu": "HighCPUUsage",
    "disk pressure": "DiskPressure",
}


def _infer_error_code(text: str) -> str:
    """Attempt to extract a known error code from free-form text."""
    lower = text.lower()
    for keyword, code in _ERROR_KEYWORDS.items():
        if keyword in lower:
            return code
    return "Unknown"
