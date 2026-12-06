"""SRE-agent gym: local models try to diagnose broken Kubernetes workloads.

For each (model, scenario) pair the runner:
  1. empties the sandbox namespace and creates the scenario's manifests,
  2. waits for the fault to show,
  3. gives the model a one-line symptom and read-only tools over the sandbox,
  4. lets it investigate for up to MAX_TURNS turns, until it calls
     submit_diagnosis(resource_kind, resource_name, explanation),
  5. grades the answer against the scenario's key and saves the transcript.

Standard library only, so it runs in a stock python image with this file
mounted from a ConfigMap. Every step is printed as it happens; follow a run
with `kubectl -n gym logs -f job/<name>`.

The runner's ServiceAccount can write to the sandbox (it has to build and tear
down scenarios). The model cannot: the only functions it is offered are the
read tools below.

Environment:
  OLLAMA_URL   model server                    (default: the in-cluster Service)
  MODELS       comma-separated Ollama tags
  SCENARIOS    comma-separated names, or "all"
  MAX_TURNS    model turns per attempt         (default 12)
  REPEATS      attempts per (model, scenario)  (default 1). One attempt is one
               sample: the same model on the same fault can pass or fail from
               run to run, because pod names and event order differ on every
               build. Each repeat also uses a different sampling seed.
  SANDBOX_NS   namespace the faults live in    (default gym-sandbox)
  RUNS_DIR     where transcripts are written   (default /runs)
  K8S_API      API server; an http:// URL (kubectl proxy) skips auth, for
               running this file from a laptop
"""
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from scenarios import SCENARIOS

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama.ollama.svc:11434")
MODELS = [m for m in os.environ.get("MODELS", "llama3.2:1b,llama3.2:3b,qwen2.5:7b").split(",") if m]
WANTED = os.environ.get("SCENARIOS", "all")
MAX_TURNS = int(os.environ.get("MAX_TURNS", "12"))
REPEATS = int(os.environ.get("REPEATS", "1"))
NS = os.environ.get("SANDBOX_NS", "gym-sandbox")
RUNS_DIR = os.environ.get("RUNS_DIR", "/runs")
K8S_API = os.environ.get("K8S_API", "https://kubernetes.default.svc")
SA = "/var/run/secrets/kubernetes.io/serviceaccount"
MAX_TOOL_CHARS = 2500  # small models have small context windows; clip tool output

# kind -> API group prefix. These are the only kinds the model can read and
# the only kinds a scenario may create.
KINDS = {
    "pods": "/api/v1", "services": "/api/v1", "configmaps": "/api/v1",
    "endpoints": "/api/v1", "events": "/api/v1",
    "deployments": "/apis/apps/v1", "replicasets": "/apis/apps/v1",
    "networkpolicies": "/apis/networking.k8s.io/v1",
}
ALIASES = {
    "pod": "pods", "po": "pods", "service": "services", "svc": "services",
    "configmap": "configmaps", "cm": "configmaps", "endpoint": "endpoints", "ep": "endpoints",
    "event": "events", "deployment": "deployments", "deploy": "deployments",
    "replicaset": "replicasets", "rs": "replicasets",
    "networkpolicy": "networkpolicies", "netpol": "networkpolicies",
}


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- Kubernetes

def k8s(method, path, body=None, raw=False):
    """One API call. Returns parsed JSON (or text when raw), or raises HTTPError."""
    headers = {"Accept": "application/json"}
    ctx = None
    if K8S_API.startswith("https"):
        headers["Authorization"] = "Bearer " + open(SA + "/token").read().strip()
        ctx = ssl.create_default_context(cafile=SA + "/ca.crt")
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(K8S_API + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
        text = resp.read().decode(errors="replace")
    return text if raw else json.loads(text)


def coll(kind):
    return f"{KINDS[kind]}/namespaces/{NS}/{kind}"


def canon(kind):
    """Map whatever the model called a kind ('Pod', 'svc', 'Deployments') to our key."""
    k = re.sub(r"[^a-z]", "", str(kind).lower())
    k = ALIASES.get(k, k)
    return k if k in KINDS else None


def clean_sandbox():
    """Delete everything a scenario can create, then wait for the pods to go."""
    for kind in ("deployments", "services", "configmaps", "networkpolicies", "pods"):
        for item in k8s("GET", coll(kind))["items"]:
            name = item["metadata"]["name"]
            if kind == "configmaps" and name == "kube-root-ca.crt":
                continue
            try:
                k8s("DELETE", f"{coll(kind)}/{name}?gracePeriodSeconds=0&propagationPolicy=Background")
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
    deadline = time.time() + 120
    while time.time() < deadline:
        if not k8s("GET", coll("pods"))["items"]:
            break
        time.sleep(2)
    else:
        raise RuntimeError("sandbox pods did not terminate")
    # Old events would leak the previous scenario's fault into this one.
    for ev in k8s("GET", coll("events"))["items"]:
        try:
            k8s("DELETE", f"{coll('events')}/{ev['metadata']['name']}")
        except urllib.error.HTTPError:
            pass


def build(scenario):
    for m in scenario["manifests"]:
        k8s("POST", coll(canon(m["kind"])), m)
    time.sleep(scenario["settle"])


# --------------------------------------------------------- tools for the model

def clip(text):
    text = text.strip() or "(empty)"
    return text if len(text) <= MAX_TOOL_CHARS else text[:MAX_TOOL_CHARS] + "\n...(truncated)"


def container_state(pod):
    out = []
    for cs in pod.get("status", {}).get("containerStatuses", []):
        state = cs.get("state", {})
        why = next((v.get("reason", k) for k, v in state.items()), "?")
        last = cs.get("lastState", {}).get("terminated", {}).get("reason")
        out.append(f"{why}" + (f" (last exit: {last})" if last else "") + f" restarts={cs.get('restartCount', 0)}")
    return "; ".join(out) or "no containers started"


def tool_list_resources(kind=None, **_):
    k = canon(kind)
    if not k:
        return f"unknown kind {kind!r}. Valid kinds: {', '.join(sorted(KINDS))}"
    if k == "events":
        return tool_get_events()
    items = k8s("GET", coll(k))["items"]
    lines = []
    for it in items:
        name, spec, status = it["metadata"]["name"], it.get("spec", {}), it.get("status", {})
        if k == "pods":
            lines.append(f"{name}  phase={status.get('phase')}  labels={it['metadata'].get('labels')}  {container_state(it)}")
        elif k in ("deployments", "replicasets"):
            lines.append(f"{name}  desired={spec.get('replicas')}  ready={status.get('readyReplicas', 0)}")
        elif k == "services":
            lines.append(f"{name}  selector={spec.get('selector')}  ports={[p.get('port') for p in spec.get('ports', [])]}")
        elif k == "endpoints":
            n = sum(len(s.get("addresses", [])) for s in it.get("subsets", []) or [])
            lines.append(f"{name}  ready_addresses={n}")
        elif k == "configmaps":
            lines.append(f"{name}  keys={list((it.get('data') or {}).keys())}")
        elif k == "networkpolicies":
            lines.append(f"{name}  podSelector={spec.get('podSelector')}  policyTypes={spec.get('policyTypes')}")
    return clip("\n".join(lines) or f"no {k} in the namespace")


def prune(obj):
    """Drop the bookkeeping fields that cost tokens and say nothing about the fault."""
    meta = obj.get("metadata", {})
    for key in ("managedFields", "uid", "resourceVersion", "creationTimestamp", "generation",
                "annotations", "generateName", "ownerReferences", "namespace"):
        meta.pop(key, None)
    return obj


def tool_describe_resource(kind=None, name=None, **_):
    k = canon(kind)
    if not k:
        return f"unknown kind {kind!r}. Valid kinds: {', '.join(sorted(KINDS))}"
    try:
        obj = k8s("GET", f"{coll(k)}/{urllib.parse.quote(str(name))}")
    except urllib.error.HTTPError as e:
        return f"{k}/{name}: HTTP {e.code} (not found?). Use list_resources to see the names that exist."
    return clip(json.dumps(prune(obj), separators=(",", ":")))


def tool_get_events(**_):
    evs = k8s("GET", coll("events"))["items"]
    evs.sort(key=lambda e: e.get("lastTimestamp") or e.get("eventTime") or "")
    lines = [f"{e.get('type')} {e.get('reason')} {e['involvedObject'].get('kind')}/{e['involvedObject'].get('name')}: "
             f"{(e.get('message') or '')[:200]}" for e in evs[-15:]]
    return clip("\n".join(lines) or "no events")


def tool_get_logs(pod=None, **_):
    """Last lines of a pod's log; falls back to the previous container if it is crash-looping."""
    base = f"{coll('pods')}/{urllib.parse.quote(str(pod))}/log?tailLines=15"
    try:
        text = k8s("GET", base, raw=True)
        if not text.strip():
            text = k8s("GET", base + "&previous=true", raw=True)
    except urllib.error.HTTPError as e:
        return f"pod {pod}: no logs (HTTP {e.code}). Use list_resources with kind 'pods' for exact pod names."
    return clip(text)


TOOLS = {
    "list_resources": (tool_list_resources, "List resources of one kind in the namespace, with a status summary.",
                       {"kind": "one of: " + ", ".join(sorted(KINDS))}),
    "describe_resource": (tool_describe_resource, "Show the full spec and status of one resource.",
                          {"kind": "resource kind", "name": "resource name"}),
    "get_events": (tool_get_events, "Show the most recent Kubernetes events in the namespace.", {}),
    "get_logs": (tool_get_logs, "Show the last log lines of a pod.", {"pod": "exact pod name"}),
    "submit_diagnosis": (None, "Submit your final answer. Ends the investigation.",
                         {"resource_kind": "kind of the one resource whose configuration is the root cause",
                          "resource_name": "name of that resource",
                          "explanation": "one or two sentences: what is wrong with it"}),
}
TOOL_SCHEMAS = [{"type": "function", "function": {
    "name": name, "description": desc,
    "parameters": {"type": "object", "required": list(params),
                   "properties": {p: {"type": "string", "description": d} for p, d in params.items()}}}}
    for name, (_, desc, params) in TOOLS.items()]

SYSTEM = (
    "You are a site reliability engineer debugging one Kubernetes namespace. Something in it is "
    "misconfigured. Investigate with the tools: look at the resources, their events and logs, and "
    "follow the evidence. Call one tool at a time. When you know the root cause, call "
    "submit_diagnosis naming the single resource whose configuration must change to fix it. "
    f"You have {MAX_TURNS} turns. Do not guess before you have looked."
)


# -------------------------------------------------------------------- the run

def chat(model, messages, seed):
    body = {"model": model, "messages": messages, "tools": TOOL_SCHEMAS, "stream": False,
            "options": {"temperature": 0, "seed": seed, "num_ctx": 8192}}
    req = urllib.request.Request(OLLAMA_URL + "/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as resp:  # first call also loads the model
        return json.loads(resp.read())


def grade(scenario, answer):
    if not answer:
        return "no-answer"
    located = (canon(answer.get("resource_kind")), str(answer.get("resource_name", "")).strip().lower()) \
        in scenario["culprits"]
    explained = bool(re.search(scenario["explain"], str(answer.get("explanation", "")), re.I))
    if located and explained:
        return "pass"
    return "located-only" if located else ("explained-only" if explained else "wrong")


def attempt(model, name, scenario, repeat):
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"Namespace: {NS}. Reported symptom: {scenario['symptom']}"}]
    answer, tool_calls, tokens, started = None, 0, 0, time.time()
    for turn in range(1, MAX_TURNS + 1):
        if turn == MAX_TURNS:
            # Without this, a model that is still exploring loses on a budget it
            # cannot see running out. Every model gets the same warning.
            messages.append({"role": "user", "content": "This is your last turn. Call submit_diagnosis now "
                             "with your best answer."})
        try:
            resp = chat(model, messages, seed=repeat)
        except Exception as e:  # a model that cannot do tool calls returns HTTP 400
            log(f"    turn {turn}: model call failed: {e}")
            messages.append({"role": "error", "content": str(e)})
            break
        tokens += resp.get("eval_count", 0)
        msg = resp["message"]
        messages.append(msg)
        calls = msg.get("tool_calls") or []
        if not calls:
            log(f"    turn {turn}: (talks) {msg.get('content', '').strip()[:160]!r}")
            messages.append({"role": "user", "content": "That was not a tool call. Call one of: "
                             + ", ".join(TOOLS) + "."})
            continue
        for call in calls:
            fn = call.get("function", {})
            fname, args = fn.get("name"), fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            tool_calls += 1
            log(f"    turn {turn}: {fname}({json.dumps(args)[:200]})")
            if fname == "submit_diagnosis":
                answer = args
                break
            if fname not in TOOLS:
                result = f"no such tool {fname!r}. Tools: {', '.join(TOOLS)}"
            else:
                try:
                    result = TOOLS[fname][0](**{k: v for k, v in args.items() if isinstance(k, str)})
                except Exception as e:
                    result = f"tool error: {e}"
            messages.append({"role": "tool", "tool_name": fname, "content": result})
        if answer:
            break
    verdict = grade(scenario, answer)
    log(f"  => {verdict}  ({turn} turns, {tool_calls} tool calls, {int(time.time() - started)}s)"
        + (f"  answer: {json.dumps(answer)[:300]}" if answer else ""))
    return {"model": model, "scenario": name, "repeat": repeat, "verdict": verdict, "answer": answer, "turns": turn,
            "tool_calls": tool_calls, "output_tokens": tokens, "seconds": int(time.time() - started),
            "transcript": messages}


def main():
    names = list(SCENARIOS) if WANTED == "all" else [s for s in WANTED.split(",") if s]
    unknown = [s for s in names if s not in SCENARIOS]
    if unknown:
        sys.exit(f"unknown scenarios: {unknown}; known: {list(SCENARIOS)}")
    run_id = time.strftime("%Y%m%d-%H%M%S")
    out_dir = os.path.join(RUNS_DIR, run_id)
    os.makedirs(out_dir, exist_ok=True)
    log(f"gym run {run_id}: models={MODELS} scenarios={names} max_turns={MAX_TURNS} repeats={REPEATS}")
    results = []
    # Models on the outer loop: Ollama holds one model in GPU memory at a time, and
    # swapping models costs more than rebuilding a scenario. The scenario is rebuilt
    # for every attempt so each model starts from the same fresh fault.
    for model in MODELS:
        for name in names:
            for repeat in range(1, REPEATS + 1):
                log(f"\n== {model} / {name} / attempt {repeat} of {REPEATS}")
                clean_sandbox()
                build(SCENARIOS[name])
                r = attempt(model, name, SCENARIOS[name], repeat)
                results.append(r)
                fname = f"{re.sub(r'[^A-Za-z0-9.]+', '-', model)}__{name}__r{repeat}.json"
                with open(os.path.join(out_dir, fname), "w") as f:
                    json.dump(r, f, indent=1)
    clean_sandbox()

    summary = [{k: v for k, v in r.items() if k != "transcript"} for r in results]
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1)
    width = max(len(n) for n in names) + 2
    log("\n" + "scenario".ljust(width) + "".join(m.ljust(16) for m in MODELS))
    def passes(model, name=None):
        rs = [r for r in results if r["model"] == model and name in (None, r["scenario"])]
        return f"{sum(1 for r in rs if r['verdict'] == 'pass')}/{len(rs)}"
    for name in names:
        log(name.ljust(width) + "".join(passes(m, name).ljust(16) for m in MODELS))
    log("passes".ljust(width) + "".join(passes(m).ljust(16) for m in MODELS))
    log(f"\ntranscripts: {out_dir}")


if __name__ == "__main__":
    main()
