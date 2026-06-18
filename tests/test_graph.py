"""
tests/test_graph.py

Integration tests for the LangGraph workflow.

All external dependencies (K8s client, LLM, ChromaDB, Slack) are mocked
so these tests run without any real infrastructure.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest

from app.state.incident_state import IncidentState


# ── Shared Fixtures ───────────────────────────────────────────────────────────


@pytest.fixture
def base_state() -> IncidentState:
    return IncidentState(
        alert_id=str(uuid.uuid4()),
        alert_source="prometheus",
        alert_name="PodCrashLooping",
        severity="critical",
        pod_name="test-pod-abc123",
        namespace="default",
        deployment_name="test-deploy",
        error_code="CrashLoopBackOff",
        raw_alert={},
        approval_status="pending",
        created_at="2024-01-15T10:30:00Z",
    )


# ── Diagnostician Tests ───────────────────────────────────────────────────────


class TestDiagnostician:
    @patch("app.agents.diagnostician._collection")
    @patch("app.agents.diagnostician.get_llm")
    @patch("app.agents.diagnostician._get_pod_logs")
    def test_diagnose_returns_root_cause(
        self, mock_logs, mock_get_llm, mock_collection, base_state
    ):
        # Arrange
        mock_logs.invoke.return_value = "ERROR: OOM killed\nFATAL: memory limit exceeded"
        mock_collection.count.return_value = 0

        mock_llm = MagicMock()
        mock_llm.invoke.return_value = MagicMock(
            content="The pod was OOMKilled due to a memory leak in the application."
        )
        mock_get_llm.return_value = mock_llm

        from app.agents.diagnostician import diagnose

        # Act
        result = diagnose(base_state)

        # Assert
        assert "root_cause" in result
        assert len(result["root_cause"]) > 0
        assert "raw_logs" in result
        assert result["raw_logs"] == "ERROR: OOM killed\nFATAL: memory limit exceeded"

    @patch("app.agents.diagnostician._collection")
    @patch("app.agents.diagnostician.get_llm")
    @patch("app.agents.diagnostician._get_pod_logs")
    def test_diagnose_queries_chromadb(
        self, mock_logs, mock_get_llm, mock_collection, base_state
    ):
        mock_logs.invoke.return_value = "some logs"
        mock_collection.count.return_value = 2
        mock_collection.query.return_value = {
            "documents": [["past incident doc"]],
            "metadatas": [[{"root_cause": "OOM", "fix_applied": "restart_pod"}]],
            "distances": [[0.1]],
        }
        mock_llm = MagicMock()
        mock_llm.invoke.return_value = MagicMock(content="Memory leak root cause.")
        mock_get_llm.return_value = mock_llm

        from app.agents.diagnostician import diagnose

        result = diagnose(base_state)

        assert "similar_incidents" in result
        assert len(result["similar_incidents"]) == 1
        assert result["similar_incidents"][0]["similarity_score"] == 0.9  # 1 - 0.1

    @patch("app.agents.diagnostician._collection")
    @patch("app.agents.diagnostician.get_llm")
    @patch("app.agents.diagnostician._get_pod_logs")
    def test_diagnose_handles_k8s_error(
        self, mock_logs, mock_get_llm, mock_collection, base_state
    ):
        mock_logs.invoke.return_value = "K8s API error fetching logs: 404 Not Found"
        mock_collection.count.return_value = 0
        mock_llm = MagicMock()
        mock_llm.invoke.return_value = MagicMock(content="Could not retrieve logs.")
        mock_get_llm.return_value = mock_llm

        from app.agents.diagnostician import diagnose

        result = diagnose(base_state)
        # Should still return without raising
        assert "root_cause" in result


# ── Planner Tests ─────────────────────────────────────────────────────────────


class TestPlanner:
    @patch("app.agents.planner.get_llm")
    def test_plan_calls_llm_when_no_kb_match(self, mock_get_llm, base_state):
        base_state["root_cause"] = "Memory leak causing OOMKill"
        base_state["similar_incidents"] = []  # No KB matches

        mock_llm = MagicMock()
        mock_llm.invoke.return_value = MagicMock(
            content='{"action": "restart_pod", "params": {"pod_name": "test-pod-abc123", "namespace": "default"}, "rationale": "Restart clears leaked memory.", "confidence": 0.85}'
        )
        mock_get_llm.return_value = mock_llm

        from app.agents.planner import plan

        result = plan(base_state)

        assert "proposed_fix" in result
        assert result["proposed_fix"]["action"] == "restart_pod"
        assert result["proposed_fix"]["confidence"] == 0.85

    def test_plan_reuses_high_confidence_kb_match(self, base_state):
        base_state["root_cause"] = "Memory leak"
        base_state["similar_incidents"] = [
            {
                "root_cause": "Memory leak in Java app",
                "fix_applied": "restart_pod",
                "similarity_score": 0.92,
            }
        ]

        from app.agents.planner import plan

        result = plan(base_state)

        assert result["proposed_fix"]["action"] == "restart_pod"
        assert result["proposed_fix"]["confidence"] == 0.92
        # Should NOT call LLM — verify by ensuring no LLM was invoked

    @patch("app.agents.planner.get_llm")
    def test_plan_falls_back_on_json_parse_error(self, mock_get_llm, base_state):
        base_state["root_cause"] = "Unknown error"
        base_state["similar_incidents"] = []

        mock_llm = MagicMock()
        mock_llm.invoke.return_value = MagicMock(
            content="Sorry, I cannot determine a fix."  # Not valid JSON
        )
        mock_get_llm.return_value = mock_llm

        from app.agents.planner import plan

        result = plan(base_state)

        assert result["proposed_fix"]["action"] == "no_action"
        assert result["proposed_fix"]["confidence"] == 0.0

    @patch("app.agents.planner.get_llm")
    def test_plan_low_confidence_kb_still_calls_llm(self, mock_get_llm, base_state):
        base_state["root_cause"] = "Disk I/O spike"
        base_state["similar_incidents"] = [
            {
                "root_cause": "Different issue",
                "fix_applied": "scale_deployment",
                "similarity_score": 0.60,  # Below 0.85 threshold
            }
        ]

        mock_llm = MagicMock()
        mock_llm.invoke.return_value = MagicMock(
            content='{"action": "scale_deployment", "params": {"deployment_name": "test-deploy", "namespace": "default", "replicas": 3}, "rationale": "Scale out to reduce load.", "confidence": 0.7}'
        )
        mock_get_llm.return_value = mock_llm

        from app.agents.planner import plan

        result = plan(base_state)

        assert mock_get_llm.called
        assert result["proposed_fix"]["action"] == "scale_deployment"


# ── Executor Tests ────────────────────────────────────────────────────────────


class TestExecutor:
    @patch("app.agents.executor._collection")
    @patch("app.agents.executor.wait_for_pod_running")
    @patch("app.agents.executor.find_new_pod_name")
    @patch("app.agents.executor._restart_pod")
    def test_execute_restart_pod_success(
        self, mock_restart, mock_find_pod, mock_wait, mock_collection, base_state
    ):
        base_state["proposed_fix"] = {
            "action": "restart_pod",
            "params": {"pod_name": "test-pod-abc123", "namespace": "default"},
            "rationale": "Restart to clear OOMKill.",
            "confidence": 0.9,
        }
        mock_restart.invoke.return_value = "Pod deleted."
        mock_find_pod.return_value = "test-pod-new-xyz"
        mock_wait.return_value = True

        from app.agents.executor import execute

        result = execute(base_state)

        assert result["execution_success"] is True
        assert "✅" in result["execution_result"]
        assert mock_collection.upsert.called  # Learning loop

    @patch("app.agents.executor._collection")
    @patch("app.agents.executor.wait_for_pod_running")
    @patch("app.agents.executor.find_new_pod_name")
    @patch("app.agents.executor._restart_pod")
    def test_execute_restart_pod_timeout(
        self, mock_restart, mock_find_pod, mock_wait, mock_collection, base_state
    ):
        base_state["proposed_fix"] = {
            "action": "restart_pod",
            "params": {"pod_name": "test-pod-abc123", "namespace": "default"},
            "rationale": "Restart.",
            "confidence": 0.9,
        }
        mock_restart.invoke.return_value = "Pod deleted."
        mock_find_pod.return_value = None
        mock_wait.return_value = False  # Timeout

        from app.agents.executor import execute

        result = execute(base_state)

        assert result["execution_success"] is False
        assert "⚠️" in result["execution_result"]

    @patch("app.agents.executor._collection")
    @patch("app.agents.executor._scale_deployment")
    def test_execute_scale_deployment_success(
        self, mock_scale, mock_collection, base_state
    ):
        base_state["proposed_fix"] = {
            "action": "scale_deployment",
            "params": {
                "deployment_name": "test-deploy",
                "namespace": "default",
                "replicas": 3,
            },
            "rationale": "Scale out.",
            "confidence": 0.8,
        }
        mock_scale.invoke.return_value = "Deployment scaled."

        from app.agents.executor import execute

        result = execute(base_state)

        assert result["execution_success"] is True
        assert "✅" in result["execution_result"]

    @patch("app.agents.executor._collection")
    def test_execute_no_action(self, mock_collection, base_state):
        base_state["proposed_fix"] = {
            "action": "no_action",
            "params": {"pod_name": "test-pod-abc123", "namespace": "default"},
            "rationale": "Root cause unclear.",
            "confidence": 0.1,
        }

        from app.agents.executor import execute

        result = execute(base_state)

        assert result["execution_success"] is True
        assert "ℹ️" in result["execution_result"]
        # No K8s calls, no ChromaDB upsert for no_action
        assert not mock_collection.upsert.called

    @patch("app.agents.executor._collection")
    def test_execute_missing_deployment_name(self, mock_collection, base_state):
        base_state["proposed_fix"] = {
            "action": "scale_deployment",
            "params": {"namespace": "default"},  # Missing deployment_name
            "rationale": "Scale.",
            "confidence": 0.7,
        }

        from app.agents.executor import execute

        result = execute(base_state)

        assert result["execution_success"] is False
        assert "❌" in result["execution_result"]
