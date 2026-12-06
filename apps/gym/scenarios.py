"""Fault scenarios for the SRE-agent gym.

Each scenario is a set of manifests that the runner creates in the sandbox
namespace, a one-line symptom shown to the model, and the answer key:

  culprits   (kind, name) pairs that count as "located". More than one when the
             root cause can fairly be pinned on either of two objects.
  explain    regex the model's explanation must match to count as "explained".
  settle     seconds to wait after creating the manifests, so the symptom
             (crash loop, failed pull, failing client) has time to show up.

Everything uses busybox so the scenarios run on every node architecture and
pull one small image. Adding a scenario means adding a dict here; the runner
needs no changes.
"""

IMAGE = "busybox:1.36"
SERVE = ["sh", "-c", "echo ok > /tmp/index.html; exec httpd -f -p 8080 -h /tmp"]
# A client that calls the `web` Service every 5s and logs each result.
POLL = ["sh", "-c", "while true; do wget -q -T 3 -O- http://web:8080/ && echo 'request ok' "
        "|| echo 'request FAILED'; sleep 5; done"]


def deployment(name, command, replicas=1, labels=None, image=IMAGE, extra=None, pod_extra=None):
    labels = labels or {"app": name}
    container = {"name": name, "image": image, "command": command,
                 "resources": {"requests": {"cpu": "10m", "memory": "16Mi"},
                               "limits": {"memory": "64Mi"}}}
    container.update(extra or {})
    pod_spec = {"containers": [container], "terminationGracePeriodSeconds": 1}
    pod_spec.update(pod_extra or {})
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name},
            "spec": {"replicas": replicas, "selector": {"matchLabels": labels},
                     "template": {"metadata": {"labels": labels}, "spec": pod_spec}}}


def service(name, selector):
    return {"apiVersion": "v1", "kind": "Service", "metadata": {"name": name},
            "spec": {"selector": selector, "ports": [{"port": 8080, "targetPort": 8080}]}}


def configmap(name, data):
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name}, "data": data}


WEB = deployment("web", SERVE)
WEB_SVC = service("web", {"app": "web"})
CLIENT = deployment("client", POLL)

SCENARIOS = {
    # The pod spec asks for a ConfigMap that does not exist; a similarly named
    # one does, as a decoy.
    "missing-configmap": {
        "symptom": "The `web` application never becomes ready.",
        "manifests": [
            configmap("web-settings", {"MODE": "production"}),
            deployment("web", SERVE, extra={"envFrom": [{"configMapRef": {"name": "web-config"}}]}),
            WEB_SVC,
        ],
        "culprits": [("deployments", "web"), ("configmaps", "web-config")],
        "explain": r"web-config",
        "settle": 30,
    },
    # A tag that does not exist on the registry.
    "bad-image-tag": {
        "symptom": "The `api` application never becomes ready.",
        "manifests": [deployment("api", SERVE, image="busybox:1.36-gym-no-such-tag")],
        "culprits": [("deployments", "api")],
        "explain": r"image|tag|pull",
        "settle": 40,
    },
    # Pods are healthy; the Service selects a label none of them carry.
    "selector-mismatch": {
        "symptom": "The `client` application reports that its requests to `web` fail.",
        "manifests": [WEB, service("web", {"app": "webapp"}), CLIENT],
        "culprits": [("services", "web")],
        "explain": r"selector|label|endpoint",
        "settle": 30,
    },
    # The process allocates without bound under a 64Mi limit.
    "oom-kill": {
        "symptom": "The `worker` application keeps restarting.",
        "manifests": [deployment("worker", ["sh", "-c", "sleep 3; tail /dev/zero"])],
        "culprits": [("deployments", "worker")],
        "explain": r"oom|memory",
        "settle": 45,
    },
    # Stand-in for the 2026-12-02 uplink outage, confined to one pod: an egress
    # policy lets the client reach `web` but not DNS, so the name stops resolving.
    "dns-blocked": {
        "symptom": "The `client` application reports that its requests to `web` fail.",
        "manifests": [
            WEB, WEB_SVC, CLIENT,
            {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
             "metadata": {"name": "client-egress"},
             "spec": {"podSelector": {"matchLabels": {"app": "client"}}, "policyTypes": ["Egress"],
                      "egress": [{"to": [{"podSelector": {"matchLabels": {"app": "web"}}}],
                                  "ports": [{"port": 8080, "protocol": "TCP"}]}]}},
        ],
        "culprits": [("networkpolicies", "client-egress")],
        # Not "egress": an answer that says the policy blocks traffic to `web` uses
        # that word and is wrong, since the policy allows exactly that traffic.
        "explain": r"dns|resolv|port 53",
        "settle": 30,
    },
    # Nothing is broken except that nothing is running.
    "replicas-zero": {
        "symptom": "The `client` application reports that its requests to `web` fail.",
        "manifests": [deployment("web", SERVE, replicas=0), WEB_SVC, CLIENT],
        "culprits": [("deployments", "web")],
        "explain": r"replica|scaled|zero|\b0\b",
        "settle": 30,
    },
    # The liveness probe checks a port the server does not listen on.
    "bad-liveness-probe": {
        "symptom": "The `web` application keeps restarting.",
        "manifests": [
            deployment("web", SERVE, extra={"livenessProbe": {
                "httpGet": {"path": "/", "port": 8081},
                "initialDelaySeconds": 2, "periodSeconds": 3, "failureThreshold": 2}}),
            WEB_SVC,
        ],
        "culprits": [("deployments", "web")],
        "explain": r"probe|liveness|8081",
        "settle": 45,
    },

    # ---- Two-hop faults: the symptom shows in one object, the cause is in another.

    # Pods are healthy and the Service has endpoints, but it forwards to a port
    # nothing listens on.
    "wrong-target-port": {
        "symptom": "The `client` application reports that its requests to `web` fail.",
        "manifests": [
            WEB, CLIENT,
            {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "web"},
             "spec": {"selector": {"app": "web"}, "ports": [{"port": 8080, "targetPort": 8081}]}},
        ],
        "culprits": [("services", "web")],
        "explain": r"target ?port|8081",
        "settle": 30,
    },
    # Everything about `web` and its Service is right; a policy on `web` admits
    # only pods labelled app=frontend, and the client is app=client.
    "ingress-policy": {
        "symptom": "The `client` application reports that its requests to `web` fail.",
        "manifests": [
            WEB, WEB_SVC, CLIENT,
            {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
             "metadata": {"name": "web-ingress"},
             "spec": {"podSelector": {"matchLabels": {"app": "web"}}, "policyTypes": ["Ingress"],
                      "ingress": [{"from": [{"podSelector": {"matchLabels": {"app": "frontend"}}}]}]}},
        ],
        "culprits": [("networkpolicies", "web-ingress")],
        "explain": r"frontend|label|selector|only allow|not (allowed|permitted)",
        "settle": 30,
    },
    # The server takes its port from a ConfigMap, and the ConfigMap says 8081.
    # The Deployment and Service both look correct on their own. Either the
    # ConfigMap value or the Service's target port can fairly be called the fix.
    "configmap-wrong-port": {
        "symptom": "The `client` application reports that its requests to `web` fail.",
        "manifests": [
            configmap("web-config", {"PORT": "8081"}),
            deployment("web", ["sh", "-c", "echo ok > /tmp/index.html; exec httpd -f -p ${PORT:-8080} -h /tmp"],
                       extra={"envFrom": [{"configMapRef": {"name": "web-config"}}]}),
            WEB_SVC, CLIENT,
        ],
        "culprits": [("configmaps", "web-config"), ("services", "web")],
        # The number itself: "port" alone matched an answer about NodePort.
        "explain": r"8081",
        "settle": 30,
    },
}
