"""
app/services/slack_service.py

Slack integration for Human-in-the-Loop approval messages.

Strategy: Simple URL-callback approach.
  - Sends a rich Slack message with [Approve] and [Reject] hyperlinks.
  - Those links point to /approve/{alert_id} and /reject/{alert_id}
    on the FastAPI server.
  - No Slack App interactivity endpoint required.
"""

from __future__ import annotations

import logging
from typing import Optional, Tuple

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from app.config import SLACK_BOT_TOKEN, SLACK_CHANNEL_ID, API_BASE_URL
from app.state.incident_state import IncidentState

logger = logging.getLogger(__name__)

_slack_client: Optional[WebClient] = None


def _get_client() -> WebClient:
    global _slack_client
    if _slack_client is None:
        if not SLACK_BOT_TOKEN:
            raise RuntimeError(
                "SLACK_BOT_TOKEN is not set. "
                "Add it to your .env file to enable Slack notifications."
            )
        _slack_client = WebClient(token=SLACK_BOT_TOKEN)
    return _slack_client


# ── Approval Request ──────────────────────────────────────────────────────────


def send_approval_request(state: IncidentState) -> Tuple[str, str]:
    """
    Post an approval message to the configured Slack channel.

    Returns (slack_ts, slack_channel) — the thread timestamp and channel
    needed to send follow-up replies.
    """
    alert_id = state.get("alert_id", "unknown")
    pod_name = state.get("pod_name", "unknown-pod")
    namespace = state.get("namespace", "default")
    error_code = state.get("error_code", "Unknown")
    severity = state.get("severity", "warning").upper()
    root_cause = state.get("root_cause", "Root cause analysis not available.")
    proposed_fix = state.get("proposed_fix", {})
    action = proposed_fix.get("action", "no_action")
    rationale = proposed_fix.get("rationale", "No rationale provided.")
    confidence = proposed_fix.get("confidence", 0.0)

    approve_url = f"{API_BASE_URL}/approve/{alert_id}"
    reject_url = f"{API_BASE_URL}/reject/{alert_id}"

    severity_emoji = {"CRITICAL": "🔴", "WARNING": "🟡", "INFO": "🔵"}.get(severity, "⚪")
    action_display = {
        "restart_pod": f"🔄 Restart pod `{pod_name}`",
        "scale_deployment": (
            f"📈 Scale deployment `{proposed_fix.get('params', {}).get('deployment_name', 'unknown')}`"
            f" → {proposed_fix.get('params', {}).get('replicas', 1)} replica(s)"
        ),
        "no_action": "⏸️ No action (monitor only)",
    }.get(action, f"Unknown action: `{action}`")

    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"{severity_emoji} Self-Healing Alert: {error_code}",
                "emoji": True,
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*Alert ID:*\n`{alert_id}`"},
                {"type": "mrkdwn", "text": f"*Severity:*\n{severity}"},
                {"type": "mrkdwn", "text": f"*Pod:*\n`{namespace}/{pod_name}`"},
                {"type": "mrkdwn", "text": f"*Error:*\n`{error_code}`"},
            ],
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*🔍 Root Cause Analysis:*\n>{root_cause}",
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"*🛠️ Proposed Fix:*\n{action_display}\n"
                    f"_Rationale: {rationale}_\n"
                    f"_Confidence: {confidence:.0%}_"
                ),
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"*⚡ Action Required — choose one:*\n"
                    f"• <{approve_url}|✅ Approve Remediation>\n"
                    f"• <{reject_url}|❌ Reject (no action)>"
                ),
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "🤖 _Self-Healing DevOps Agent • Powered by LangGraph_",
                }
            ],
        },
    ]

    channel = SLACK_CHANNEL_ID or "#devops-alerts"

    try:
        client = _get_client()
        response = client.chat_postMessage(
            channel=channel,
            text=f"[{severity}] Incident {alert_id}: {error_code} on {pod_name} — approval required",
            blocks=blocks,
        )
        slack_ts: str = response["ts"]
        slack_channel: str = response["channel"]
        logger.info(
            "[slack] Approval message sent to %s (ts=%s)", slack_channel, slack_ts
        )
        return slack_ts, slack_channel

    except SlackApiError as exc:
        logger.error("[slack] Failed to send approval message: %s", exc.response["error"])
        # Return empty strings — the graph continues, just without Slack
        return "", channel

    except RuntimeError as exc:
        # SLACK_BOT_TOKEN not configured
        logger.warning("[slack] %s — printing approval links to console instead.", exc)
        print(
            f"\n{'='*60}\n"
            f"[HITL] Incident {alert_id} requires approval.\n"
            f"  Approve: {approve_url}\n"
            f"  Reject:  {reject_url}\n"
            f"{'='*60}\n"
        )
        return "", channel


# ── Follow-up Thread Reply ────────────────────────────────────────────────────


def send_followup(channel: str, thread_ts: str, text: str) -> None:
    """
    Reply to an existing Slack thread with the remediation outcome.
    Falls back to console logging if Slack is not configured.
    """
    if not channel or not thread_ts:
        logger.info("[slack] No thread context — logging follow-up to console: %s", text)
        print(f"\n[SLACK FOLLOWUP] {text}\n")
        return

    try:
        client = _get_client()
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=text,
        )
        logger.info("[slack] Follow-up posted to thread ts=%s", thread_ts)
    except (SlackApiError, RuntimeError) as exc:
        logger.error("[slack] Failed to post follow-up: %s", exc)
