import json
import logging
import os
import time

import yaml
from flask import Flask, Response, jsonify, request
from kubernetes import client, config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

app = Flask(__name__)

# Metrics
failover_active = False
failover_events_total = 0
last_event_timestamp = 0


def load_targets():
    config_path = os.environ.get("CONFIG_PATH", "/config/targets.yaml")
    with open(config_path) as f:
        return yaml.safe_load(f)


def get_k8s_clients():
    config.load_incluster_config()
    return client.AppsV1Api(), client.CustomObjectsApi()


def scale_deployments(apps_api, deployments, replicas):
    for target in deployments:
        name = target["name"]
        namespace = target["namespace"]
        try:
            apps_api.patch_namespaced_deployment_scale(
                name=name,
                namespace=namespace,
                body={"spec": {"replicas": replicas}},
            )
            log.info("Scaled %s/%s to %d replicas", namespace, name, replicas)
        except client.exceptions.ApiException as e:
            log.error("Failed to scale %s/%s: %s", namespace, name, e.reason)


def patch_flux_kustomizations(custom_api, kustomizations, suspend):
    for target in kustomizations:
        name = target["name"]
        namespace = target["namespace"]
        try:
            custom_api.patch_namespaced_custom_object(
                group="kustomize.toolkit.fluxcd.io",
                version="v1",
                namespace=namespace,
                plural="kustomizations",
                name=name,
                body={"spec": {"suspend": suspend}},
            )
            log.info(
                "%s Flux Kustomization %s/%s",
                "Suspended" if suspend else "Resumed",
                namespace,
                name,
            )
        except client.exceptions.ApiException as e:
            log.error(
                "Failed to patch Flux Kustomization %s/%s: %s",
                namespace,
                name,
                e.reason,
            )


def handle_firing(targets):
    apps_api, custom_api = get_k8s_clients()
    log.info("WAN failover detected - scaling down %d targets", len(targets.get("deployments", [])))
    scale_deployments(apps_api, targets.get("deployments", []), 0)
    patch_flux_kustomizations(custom_api, targets.get("flux_kustomizations", []), True)


def handle_resolved(targets):
    apps_api, custom_api = get_k8s_clients()
    log.info("WAN restored - scaling up %d targets", len(targets.get("deployments", [])))
    patch_flux_kustomizations(custom_api, targets.get("flux_kustomizations", []), False)
    scale_deployments(apps_api, targets.get("deployments", []), 1)


@app.route("/webhook", methods=["POST"])
def webhook():
    global failover_active, failover_events_total, last_event_timestamp

    payload = request.get_json(silent=True)
    if not payload:
        return jsonify({"error": "invalid payload"}), 400

    status = payload.get("status")
    if status not in ("firing", "resolved"):
        return jsonify({"error": f"unknown status: {status}"}), 400

    targets = load_targets()
    failover_events_total += 1
    last_event_timestamp = time.time()

    if status == "firing":
        failover_active = True
        handle_firing(targets)
    else:
        failover_active = False
        handle_resolved(targets)

    return jsonify({"status": "ok", "action": status})


@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok"})


@app.route("/metrics")
def metrics():
    lines = [
        "# HELP wan_failover_active Whether WAN failover is currently active",
        "# TYPE wan_failover_active gauge",
        f"wan_failover_active {1 if failover_active else 0}",
        "# HELP wan_failover_events_total Total number of failover webhook events received",
        "# TYPE wan_failover_events_total counter",
        f"wan_failover_events_total {failover_events_total}",
        "# HELP wan_failover_last_event_timestamp_seconds Unix timestamp of the last event",
        "# TYPE wan_failover_last_event_timestamp_seconds gauge",
        f"wan_failover_last_event_timestamp_seconds {last_event_timestamp}",
    ]
    return Response("\n".join(lines) + "\n", mimetype="text/plain")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)
