"""
app/tools/k8s_tools.py

LangChain-compatible Kubernetes tool wrappers.

Each function is decorated with @tool so the LLM planner can invoke them
via LangChain's tool-calling interface.  The raw kubernetes-python-client
calls are also used directly by the executor agent.

Auth strategy:
  - If KUBECONFIG_PATH env var is set → load that file.
  - Otherwise → attempt in-cluster config (running inside K8s).
"""

from __future__ import annotations

import logging
import os
import time
from typing import Optional

from kubernetes import client, config
from kubernetes.client.rest import ApiException
from langchain_core.tools import tool

logger = logging.getLogger(__name__)


# ── Client Initialisation ─────────────────────────────────────────────────────


def _load_k8s_config() -> None:
    """Load the Kubernetes client configuration (idempotent)."""
    kubeconfig_path = os.getenv("KUBECONFIG_PATH", "").strip()
    if kubeconfig_path:
        config.load_kube_config(config_file=kubeconfig_path)
        logger.debug("K8s config loaded from file: %s", kubeconfig_path)
    else:
        try:
            config.load_incluster_config()
            logger.debug("K8s in-cluster config loaded.")
        except config.ConfigException:
            try:
                # Fallback for local dev without explicit KUBECONFIG_PATH
                config.load_kube_config()
                logger.debug("K8s default kubeconfig loaded.")
            except config.ConfigException:
                logger.warning(
                    "No Kubernetes configuration found (in-cluster and local kubeconfig both "
                    "unavailable). K8s tools will return errors until a cluster is configured. "
                    "Set KUBECONFIG_PATH in .env to point to your kubeconfig file."
                )


# Initialise once at module import time — failures are non-fatal in local dev.
try:
    _load_k8s_config()
except Exception as _k8s_init_exc:  # noqa: BLE001
    logger.warning("K8s client initialisation skipped: %s", _k8s_init_exc)


# ── Tools ─────────────────────────────────────────────────────────────────────


@tool
def get_pod_logs(pod_name: str, namespace: str = "default", since_seconds: int = 300) -> str:
    """
    Fetch the most recent logs from a Kubernetes pod.

    Args:
        pod_name: Name of the pod.
        namespace: Kubernetes namespace (default: 'default').
        since_seconds: How far back to look in seconds (default: 300 = 5 min).

    Returns:
        Log lines as a single string, or an error message.
    """
    v1 = client.CoreV1Api()
    try:
        logs = v1.read_namespaced_pod_log(
            name=pod_name,
            namespace=namespace,
            since_seconds=since_seconds,
            tail_lines=200,
            timestamps=True,
        )
        logger.info("Fetched logs for pod %s/%s (%d chars)", namespace, pod_name, len(logs))
        return logs or "(no log output in the requested window)"
    except ApiException as exc:
        err = f"K8s API error fetching logs for {namespace}/{pod_name}: {exc.status} {exc.reason}"
        logger.error(err)
        return err


@tool
def restart_pod(pod_name: str, namespace: str = "default") -> str:
    """
    Restart a Kubernetes pod by deleting it (the owning controller recreates it).

    Args:
        pod_name: Name of the pod to delete.
        namespace: Kubernetes namespace (default: 'default').

    Returns:
        Confirmation message or error description.
    """
    v1 = client.CoreV1Api()
    try:
        v1.delete_namespaced_pod(
            name=pod_name,
            namespace=namespace,
            body=client.V1DeleteOptions(grace_period_seconds=0),
        )
        msg = f"Pod {namespace}/{pod_name} deleted — controller will recreate it."
        logger.info(msg)
        return msg
    except ApiException as exc:
        err = f"K8s API error restarting pod {namespace}/{pod_name}: {exc.status} {exc.reason}"
        logger.error(err)
        return err


@tool
def scale_deployment(
    deployment_name: str,
    namespace: str = "default",
    replicas: int = 1,
) -> str:
    """
    Scale a Kubernetes Deployment to the specified number of replicas.

    Args:
        deployment_name: Name of the Deployment resource.
        namespace: Kubernetes namespace (default: 'default').
        replicas: Target replica count.

    Returns:
        Confirmation message or error description.
    """
    apps_v1 = client.AppsV1Api()
    try:
        apps_v1.patch_namespaced_deployment_scale(
            name=deployment_name,
            namespace=namespace,
            body={"spec": {"replicas": replicas}},
        )
        msg = f"Deployment {namespace}/{deployment_name} scaled to {replicas} replicas."
        logger.info(msg)
        return msg
    except ApiException as exc:
        err = (
            f"K8s API error scaling deployment {namespace}/{deployment_name}: "
            f"{exc.status} {exc.reason}"
        )
        logger.error(err)
        return err


@tool
def get_pod_status(pod_name: str, namespace: str = "default") -> str:
    """
    Return the current phase and container statuses of a pod.

    Args:
        pod_name: Name of the pod.
        namespace: Kubernetes namespace (default: 'default').

    Returns:
        A human-readable status string.
    """
    v1 = client.CoreV1Api()
    try:
        pod = v1.read_namespaced_pod(name=pod_name, namespace=namespace)
        phase = pod.status.phase or "Unknown"
        conditions = [
            f"{c.type}={c.status}" for c in (pod.status.conditions or [])
        ]
        return f"Pod {namespace}/{pod_name} — phase={phase}, conditions=[{', '.join(conditions)}]"
    except ApiException as exc:
        err = f"K8s API error reading pod {namespace}/{pod_name}: {exc.status} {exc.reason}"
        logger.error(err)
        return err


# ── Direct (non-tool) helpers for the executor ───────────────────────────────


def wait_for_pod_running(
    pod_name: str,
    namespace: str = "default",
    timeout_seconds: int = 120,
    poll_interval: int = 5,
) -> bool:
    """
    Poll until the pod reaches the Running phase or the timeout expires.

    Returns True if the pod is Running, False otherwise.
    """
    v1 = client.CoreV1Api()
    deadline = time.time() + timeout_seconds
    logger.info(
        "Waiting for pod %s/%s to reach Running (timeout=%ds)...",
        namespace, pod_name, timeout_seconds,
    )
    while time.time() < deadline:
        try:
            pod = v1.read_namespaced_pod(name=pod_name, namespace=namespace)
            phase = pod.status.phase
            if phase == "Running":
                logger.info("Pod %s/%s is Running.", namespace, pod_name)
                return True
            logger.debug("Pod phase=%s — waiting...", phase)
        except ApiException:
            logger.debug("Pod not found yet — controller may still be creating it...")
        time.sleep(poll_interval)

    logger.warning("Timed out waiting for pod %s/%s to reach Running.", namespace, pod_name)
    return False


def find_new_pod_name(
    label_selector: str,
    namespace: str = "default",
    timeout_seconds: int = 30,
) -> Optional[str]:
    """
    After a pod is deleted, find the name of its replacement by label selector.

    Returns the pod name or None if not found within the timeout.
    """
    v1 = client.CoreV1Api()
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        pods = v1.list_namespaced_pod(namespace=namespace, label_selector=label_selector)
        if pods.items:
            return pods.items[0].metadata.name
        time.sleep(3)
    return None


# ── Exported tool list (for LangChain agent binding) ─────────────────────────

K8S_TOOLS = [get_pod_logs, restart_pod, scale_deployment, get_pod_status]
