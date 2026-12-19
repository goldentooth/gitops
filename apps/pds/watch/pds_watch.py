#!/usr/bin/env python3
"""pds-watch: a daily, read-only check of the Goldentooth PDS (pds.goldentooth.net).

Runs as a CronJob in the pds namespace (apps/pds/watch/). Uses only public XRPC
endpoints, the relay's public API and ghcr's anonymous tag list: it holds no PDS
credential and changes nothing on the PDS.

Checks: health and version against upstream's latest image tag; sign-up policy
(inviteCodeRequired) and the published contact address; the account list against accounts.json (a new or missing
account alerts); each account's posts/likes/reposts/follows over the last 24 h
against thresholds; the relay's host status and per-account status (a change
alerts, either way); how the relay lists the deleted spam accounts; TLS expiry.

Results: one JSON line on stdout (Loki keeps it), and the ConfigMap pds-watch-state
(last.json, history.json: one row a day for 90 days; prev.json: what the next run
diffs against). Alerts go to Alertmanager's v2 API: severity critical reaches the
phone ntfy channel (phone-critical receiver), warning the cluster ntfy. Exit 1 only
when the check itself couldn't run (the PrometheusRule PDSWatchNotRunning catches
a job that fails or stops).
"""
import datetime as dt
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HOST = os.environ.get("PDS_HOST", "pds.goldentooth.net")
PDS = os.environ.get("PDS_URL", f"https://{HOST}")
RELAY = os.environ.get("RELAY_URL", "https://bsky.network")
AM = os.environ.get("ALERTMANAGER_URL", "http://monitoring-kube-prometheus-alertmanager.monitoring.svc:9093")
CONF = os.environ.get("CONF_DIR", "/etc/pds-watch")
STATE_CM = os.environ.get("STATE_CONFIGMAP", "pds-watch-state")
NS = os.environ.get("NAMESPACE", "pds")
DRY = os.environ.get("DRY_RUN") == "1"
CONTACT = os.environ.get("PDS_CONTACT", "pds@goldentooth.net")  # expected describeServer contact
UA = {"User-Agent": "goldentooth-pds-watch/1"}

# Per account, per 24 h. Dec 2026 baseline: at most 12 posts/day, 0 likes, 0 reposts,
# follows only at creation (5, each other).
THRESHOLDS = {"app.bsky.feed.post": 60, "app.bsky.feed.like": 50,
              "app.bsky.feed.repost": 30, "app.bsky.graph.follow": 10}
VERSION_GRACE_DAYS = 30  # the monthly maintenance should land well inside this
CERT_WARN_DAYS, CERT_CRIT_DAYS = 21, 7


def get_json(url, timeout=30, headers=None):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def xrpc(base, method, **params):
    return get_json(f"{base}/xrpc/{method}?{urllib.parse.urlencode(params)}")


def now():
    return dt.datetime.now(dt.timezone.utc)


def parse_time(s):
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def vkey(v):
    return tuple(int(x) for x in v.split("."))


# --- checks -------------------------------------------------------------------

def check_version():
    health = get_json(f"{PDS}/xrpc/_health")
    running = health.get("version")
    tok = get_json("https://ghcr.io/token?scope=repository:bluesky-social/pds:pull")["token"]
    tags = get_json("https://ghcr.io/v2/bluesky-social/pds/tags/list?n=5000",
                    headers={"Authorization": f"Bearer {tok}"})["tags"]
    rel = sorted((t for t in tags if t.count(".") == 2 and t.replace(".", "").isdigit()), key=vkey)
    latest = rel[-1]
    released = None
    try:  # the upstream repo tags each release v<version>
        c = get_json(f"https://api.github.com/repos/bluesky-social/pds/commits/v{latest}")
        released = c["commit"]["committer"]["date"]
    except Exception:
        pass
    return {"running": running, "latest": latest, "latest_released": released,
            "current": running == latest, "health": health}


def check_server():
    d = xrpc(PDS, "com.atproto.server.describeServer")
    return {"inviteCodeRequired": d.get("inviteCodeRequired"), "contact": d.get("contact") or {},
            "availableUserDomains": d.get("availableUserDomains")}


def list_repos():
    repos, cur = [], None
    while True:
        q = {"limit": 1000}
        if cur:
            q["cursor"] = cur
        d = xrpc(PDS, "com.atproto.sync.listRepos", **q)
        repos += d.get("repos", [])
        nxt = d.get("cursor")
        if not nxt or not d.get("repos") or nxt == cur:
            return repos
        cur = nxt


def count_recent(did, collection, since):
    """Records in `collection` created since `since`, newest first (TID rkeys)."""
    n, cur = 0, None
    for _ in range(50):
        q = {"repo": did, "collection": collection, "limit": 100}
        if cur:
            q["cursor"] = cur
        d = xrpc(PDS, "com.atproto.repo.listRecords", **q)
        recs = d.get("records", [])
        old = 0
        for r in recs:
            t = parse_time(r["value"].get("createdAt", ""))
            if t and t >= since:
                n += 1
            else:
                old += 1
        cur = d.get("cursor")
        if not cur or not recs or old == len(recs):
            break
    return n


def check_accounts(known):
    since = now() - dt.timedelta(hours=24)
    out = {}
    for r in list_repos():
        did = r["did"]
        acct = {"active": r.get("active"), "status": r.get("status")}
        try:
            acct["handle"] = xrpc(PDS, "com.atproto.repo.describeRepo", repo=did).get("handle")
        except Exception as e:
            acct["handle"] = known.get(did, {}).get("handle")  # deactivated repos don't describe
            acct["describe_error"] = str(e)[:120]
        acct["project"] = known.get(did, {}).get("project")
        if r.get("active", True):
            acct["last24h"] = {c.split(".")[-1]: count_recent(did, c, since) for c in THRESHOLDS}
        try:
            rs = xrpc(RELAY, "com.atproto.sync.getRepoStatus", did=did)
            acct["relay"] = rs.get("status") or ("active" if rs.get("active") else "inactive")
        except urllib.error.HTTPError as e:
            acct["relay"] = f"http {e.code}"
        out[did] = acct
    return out


def check_relay_host():
    d = xrpc(RELAY, "com.atproto.sync.getHostStatus", hostname=HOST)
    return {k: d.get(k) for k in ("status", "accountCount", "seq")}


def check_removed(dids):
    counts = {}
    for did in dids:
        try:
            rs = xrpc(RELAY, "com.atproto.sync.getRepoStatus", did=did)
            s = rs.get("status") or ("active" if rs.get("active") else "inactive")
        except urllib.error.HTTPError as e:
            s = "not found" if e.code in (400, 404) else f"http {e.code}"
        except Exception:
            s = "error"
        counts[s] = counts.get(s, 0) + 1
        time.sleep(0.1)  # gentle on the relay: ~2 minutes for the list
    return counts


def check_cert():
    ctx = ssl.create_default_context()
    with socket.create_connection((HOST, 443), timeout=15) as s:
        with ctx.wrap_socket(s, server_hostname=HOST) as t:
            cert = t.getpeercert()
    exp = dt.datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(tzinfo=dt.timezone.utc)
    return {"not_after": exp.isoformat(), "days_left": (exp - now()).days}


# --- state (ConfigMap via the in-cluster API) -----------------------------------

SA = "/var/run/secrets/kubernetes.io/serviceaccount"


def kube(method, path, body=None):
    tok = open(f"{SA}/token").read().strip()
    ctx = ssl.create_default_context(cafile=f"{SA}/ca.crt")
    req = urllib.request.Request(
        f"https://kubernetes.default.svc{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, context=ctx, timeout=20) as r:
        return json.load(r)


def load_state():
    if DRY or not os.path.exists(f"{SA}/token"):
        p = os.environ.get("STATE_FILE")
        return json.load(open(p)) if p and os.path.exists(p) else {}
    try:
        return kube("GET", f"/api/v1/namespaces/{NS}/configmaps/{STATE_CM}").get("data", {}) or {}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def save_state(existing, data):
    if DRY or not os.path.exists(f"{SA}/token"):
        p = os.environ.get("STATE_FILE")
        if p:
            json.dump(data, open(p, "w"))
        return
    body = {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": STATE_CM, "namespace": NS, "labels": {"app": "pds-watch"}},
            "data": data}
    if existing is None:
        kube("POST", f"/api/v1/namespaces/{NS}/configmaps", body)
    else:
        kube("PUT", f"/api/v1/namespaces/{NS}/configmaps/{STATE_CM}", body)


# --- alerts -------------------------------------------------------------------

def alert(alerts, name, severity, summary, description, hours=25, **labels):
    alerts.append({"labels": {"alertname": name, "severity": severity, "namespace": NS,
                              "service": "pds", **labels},
                   "annotations": {"summary": summary, "description": description},
                   "endsAt": (now() + dt.timedelta(hours=hours)).isoformat()})


def send_alerts(alerts):
    if not alerts or DRY:
        return
    req = urllib.request.Request(f"{AM}/api/v2/alerts", method="POST",
                                 data=json.dumps(alerts).encode(),
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=20).read()


# --- main ---------------------------------------------------------------------

def main():
    known = json.load(open(f"{CONF}/accounts.json"))
    removed = [l.strip() for l in open(f"{CONF}/removed-dids.txt") if l.startswith("did:")]
    raw_state = load_state()
    state = raw_state or {}
    prev = json.loads(state.get("prev.json", "{}"))
    alerts, errors = [], []
    r = {"time": now().isoformat(timespec="seconds"), "host": HOST}

    for key, fn in (("version", check_version), ("server", check_server),
                    ("relay_host", check_relay_host), ("cert", check_cert),
                    ("accounts", lambda: check_accounts(known)),
                    ("relay_removed_spam", lambda: check_removed(removed))):
        try:
            r[key] = fn()
        except Exception as e:  # one failed check doesn't stop the others
            errors.append(f"{key}: {type(e).__name__}: {str(e)[:160]}")
    r["errors"] = errors

    v = r.get("version")
    if v and not v["current"]:
        rel = parse_time(v["latest_released"] or "")
        age = (now() - rel).days if rel else None
        if age is None or age > VERSION_GRACE_DAYS:
            alert(alerts, "PDSVersionBehind", "warning", "PDS is behind upstream",
                  f"Running {v['running']}; upstream {v['latest']} released {age} days ago. "
                  "Run the monthly PDS maintenance (small-council plans/pds-maintenance.md).")
    s = r.get("server")
    if s and s["inviteCodeRequired"] is not True:
        alert(alerts, "PDSOpenSignup", "critical", "PDS sign-up is open",
              "describeServer says inviteCodeRequired is not true. Open registration let "
              "spammers create 1,036 accounts in 2026. Set PDS_INVITE_REQUIRED=true now.")
    if s and (s.get("contact") or {}).get("email") != CONTACT:
        alert(alerts, "PDSContactMissing", "warning", "PDS contact address is not published",
              f"describeServer contact is {s.get('contact')}, expected {CONTACT}. "
              "Set PDS_CONTACT_EMAIL_ADDRESS in apps/pds/deployment.yaml.")
    accts = r.get("accounts")
    if accts is not None:
        for did, a in accts.items():
            if did not in known:
                alert(alerts, "PDSUnknownAccount", "critical", "Unknown account on the PDS",
                      f"{a.get('handle')} ({did}) is not in apps/pds/watch/accounts.json. "
                      "Check who made it; add it there if it is ours, take it down if not.",
                      did=did)
            for col, n in (a.get("last24h") or {}).items():
                lim = THRESHOLDS[f"app.bsky.{'graph' if col == 'follow' else 'feed'}.{col}"]
                lim = known.get(did, {}).get("limits", {}).get(col, lim)
                if n > lim:
                    alert(alerts, "PDSPostingSpike", "critical", "PDS account over its rate",
                          f"{a.get('handle')}: {n} {col}s in 24 h (limit {lim}).", did=did, kind=col)
            old = prev.get("accounts", {}).get(did, {}).get("relay")
            if old and a.get("relay") != old:
                alert(alerts, "PDSRelayAccountStatusChanged", "critical",
                      "Relay status of a PDS account changed",
                      f"{a.get('handle')}: relay status {old} -> {a.get('relay')}.", hours=2, did=did)
        for did in known:
            if did not in accts and not known[did].get("retired"):
                alert(alerts, "PDSAccountMissing", "warning", "Expected PDS account is gone",
                      f"{known[did].get('handle')} ({did}) is in accounts.json but not on the PDS.",
                      did=did)
    rh, old_rh = r.get("relay_host"), prev.get("relay_host")
    if rh and rh.get("status") != "active":
        alert(alerts, "PDSRelayHostNotActive", "critical", "Relay does not list the PDS as active",
              f"bsky.network getHostStatus: {rh.get('status')}.")
    if rh and old_rh and rh.get("status") != old_rh.get("status"):
        alert(alerts, "PDSRelayHostStatusChanged", "critical", "Relay host status changed",
              f"{old_rh.get('status')} -> {rh.get('status')}.", hours=2)
    rs, old_rs = r.get("relay_removed_spam"), prev.get("relay_removed_spam")
    if rs and old_rs and rs.get("throttled", 0) < old_rs.get("throttled", 0) and rs.get("throttled", 0) == 0:
        alert(alerts, "PDSRelaySpamCleared", "critical", "Relay no longer throttles the old spam DIDs",
              f"Relay statuses of the 1,036 deleted spam accounts: {rs}.", hours=2)
    c = r.get("cert")
    if c and c["days_left"] < CERT_WARN_DAYS:
        alert(alerts, "PDSCertExpiring", "critical" if c["days_left"] < CERT_CRIT_DAYS else "warning",
              "PDS certificate near expiry", f"{c['days_left']} days left ({c['not_after']}).")
    if errors:
        alert(alerts, "PDSWatchCheckFailed", "warning", "pds-watch could not run every check",
              "; ".join(errors))

    r["alerts"] = [a["labels"]["alertname"] for a in alerts]
    print(json.dumps(r, sort_keys=True))
    send_alerts(alerts)

    hist = json.loads(state.get("history.json", "[]"))
    row = {"date": r["time"][:10], "version": (v or {}).get("running"),
           "latest": (v or {}).get("latest"),
           "invite_required": (s or {}).get("inviteCodeRequired"),
           "accounts": len(accts) if accts is not None else None,
           "unknown": sum(1 for d in (accts or {}) if d not in known),
           "posts24h": sum((a.get("last24h") or {}).get("post", 0) for a in (accts or {}).values()),
           "max_posts24h": max([(a.get("last24h") or {}).get("post", 0) for a in (accts or {}).values()] or [0]),
           "relay_host": (rh or {}).get("status"),
           "relay_accounts": {d[-8:]: a.get("relay") for d, a in (accts or {}).items()},
           "relay_spam": rs, "cert_days": (c or {}).get("days_left"),
           "alerts": r["alerts"], "errors": len(errors)}
    hist = [h for h in hist if h.get("date") != row["date"]][-89:] + [row]
    save_state(raw_state, {"last.json": json.dumps(r, sort_keys=True), "history.json": json.dumps(hist),
                           "prev.json": json.dumps({"accounts": accts or prev.get("accounts", {}),
                                                    "relay_host": rh or old_rh,
                                                    "relay_removed_spam": rs or old_rs})})
    # A failed check is reported (alert above); only a run where nothing worked fails the job.
    return 1 if len(errors) >= 5 else 0


if __name__ == "__main__":
    sys.exit(main())
