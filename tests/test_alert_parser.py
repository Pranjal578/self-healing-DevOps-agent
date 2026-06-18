"""
tests/test_alert_parser.py

Unit tests for the alert_parser module.
No external dependencies — purely tests normalisation logic.
"""

import json
import os
from pathlib import Path

import pytest

from app.tools.alert_parser import (
    AlertPayload,
    _extract_severity,
    _infer_error_code,
    parse_datadog,
    parse_prometheus,
)

FIXTURES = Path(__file__).parent / "fixtures"


# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def prometheus_payload():
    return json.loads((FIXTURES / "prometheus_alert.json").read_text())


@pytest.fixture
def datadog_payload():
    return json.loads((FIXTURES / "datadog_alert.json").read_text())


# ── Prometheus Tests ──────────────────────────────────────────────────────────


class TestParsePrometheus:
    def test_returns_list(self, prometheus_payload):
        results = parse_prometheus(prometheus_payload)
        assert isinstance(results, list)

    def test_parses_firing_alert(self, prometheus_payload):
        results = parse_prometheus(prometheus_payload)
        assert len(results) == 1

    def test_alert_source(self, prometheus_payload):
        alert = parse_prometheus(prometheus_payload)[0]
        assert alert.alert_source == "prometheus"

    def test_pod_name_extracted(self, prometheus_payload):
        alert = parse_prometheus(prometheus_payload)[0]
        assert alert.pod_name == "my-app-7d9f8b-xk2pq"

    def test_namespace_extracted(self, prometheus_payload):
        alert = parse_prometheus(prometheus_payload)[0]
        assert alert.namespace == "production"

    def test_error_code_extracted(self, prometheus_payload):
        alert = parse_prometheus(prometheus_payload)[0]
        assert alert.error_code == "CrashLoopBackOff"

    def test_severity_critical(self, prometheus_payload):
        alert = parse_prometheus(prometheus_payload)[0]
        assert alert.severity == "critical"

    def test_ignores_resolved_alerts(self, prometheus_payload):
        # Mark all alerts as resolved
        for a in prometheus_payload["alerts"]:
            a["status"] = "resolved"
        results = parse_prometheus(prometheus_payload)
        assert len(results) == 0

    def test_empty_alerts_list(self):
        results = parse_prometheus({"alerts": []})
        assert results == []

    def test_missing_pod_label_falls_back_to_instance(self):
        payload = {
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "TestAlert",
                        "instance": "fallback-pod-123",
                        "severity": "warning",
                    },
                }
            ]
        }
        results = parse_prometheus(payload)
        assert results[0].pod_name == "fallback-pod-123"

    def test_raw_alert_preserved(self, prometheus_payload):
        alert = parse_prometheus(prometheus_payload)[0]
        assert alert.raw_alert == prometheus_payload["alerts"][0]


# ── Datadog Tests ─────────────────────────────────────────────────────────────


class TestParseDatadog:
    def test_returns_alert_payload(self, datadog_payload):
        result = parse_datadog(datadog_payload)
        assert isinstance(result, AlertPayload)

    def test_alert_source(self, datadog_payload):
        result = parse_datadog(datadog_payload)
        assert result.alert_source == "datadog"

    def test_pod_name_from_tags(self, datadog_payload):
        result = parse_datadog(datadog_payload)
        assert result.pod_name == "api-service-6c8b4d-zp9mn"

    def test_namespace_from_tags(self, datadog_payload):
        result = parse_datadog(datadog_payload)
        assert result.namespace == "production"

    def test_deployment_from_tags(self, datadog_payload):
        result = parse_datadog(datadog_payload)
        assert result.deployment_name == "api-service"

    def test_error_code_from_tags(self, datadog_payload):
        result = parse_datadog(datadog_payload)
        assert result.error_code == "OOMKilled"

    def test_severity_critical_from_priority_1(self, datadog_payload):
        result = parse_datadog(datadog_payload)
        assert result.severity == "critical"

    def test_severity_warning_from_priority_2(self, datadog_payload):
        datadog_payload["priority"] = 2
        result = parse_datadog(datadog_payload)
        assert result.severity == "warning"

    def test_severity_info_from_priority_3(self, datadog_payload):
        datadog_payload["priority"] = 3
        result = parse_datadog(datadog_payload)
        assert result.severity == "info"

    def test_raw_alert_preserved(self, datadog_payload):
        result = parse_datadog(datadog_payload)
        assert result.raw_alert == datadog_payload


# ── Helper Function Tests ─────────────────────────────────────────────────────


class TestHelpers:
    @pytest.mark.parametrize("value,expected", [
        ("critical", "critical"),
        ("CRITICAL", "critical"),
        ("page", "critical"),
        ("warning", "warning"),
        ("warn", "warning"),
        ("info", "info"),
        ("low", "info"),
        ("", "info"),
    ])
    def test_extract_severity(self, value, expected):
        assert _extract_severity(value) == expected

    @pytest.mark.parametrize("text,expected", [
        ("Pod OOMKilled in production", "OOMKilled"),
        ("CrashLoopBackOff detected", "CrashLoopBackOff"),
        ("Container was evicted", "Evicted"),
        ("High memory usage on node", "HighMemoryUsage"),
        ("High CPU alert", "HighCPUUsage"),
        ("Some unknown error", "Unknown"),
        ("", "Unknown"),
    ])
    def test_infer_error_code(self, text, expected):
        assert _infer_error_code(text) == expected
