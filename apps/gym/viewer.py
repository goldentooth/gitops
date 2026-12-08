"""Read-only web viewer for gym runs.

Serves the transcripts the runner wrote to RUNS_DIR:
  /                    every run, newest first, with each model's pass count
  /run/<id>            scenario x model grid; one coloured link per attempt
  /run/<id>/<file>     one attempt as a conversation: what the model called,
                       what the tool returned, what it finally submitted

Standard library only, same as the runner. It never writes, and the volume is
mounted read-only. Everything from a transcript is HTML-escaped: a model's
output is untrusted text.
"""
import html
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RUNS_DIR = os.environ.get("RUNS_DIR", "/runs")
SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")  # run ids and file names; no slashes, no leading dot
COLOURS = {"pass": "#2e7d32", "located-only": "#b26a00", "explained-only": "#b26a00",
           "wrong": "#b71c1c", "no-answer": "#616161"}
CSS = """body{font:15px/1.5 system-ui,sans-serif;max-width:1000px;margin:2rem auto;padding:0 1rem;
background:#111;color:#ddd}a{color:#8ab4f8}table{border-collapse:collapse}td,th{padding:.35rem .7rem;
border-bottom:1px solid #333;text-align:left}pre{white-space:pre-wrap;word-break:break-word;margin:0;
font:13px/1.4 ui-monospace,monospace}.m{margin:.6rem 0;padding:.6rem .8rem;border-radius:6px;background:#1c1c1c}
.system,.user{border-left:3px solid #555}.assistant{border-left:3px solid #8ab4f8}.tool{border-left:3px solid #666;
color:#aaa}.call{color:#ffd54f}.role{font-size:12px;text-transform:uppercase;color:#888}
.v{display:inline-block;padding:0 .45rem;margin-right:.2rem;border-radius:4px;color:#fff;text-decoration:none}"""

e = html.escape


def page(title, body):
    return f"<!doctype html><meta charset=utf-8><title>{e(title)}</title><style>{CSS}</style><h2>{e(title)}</h2>{body}"


def load_summary(run):
    try:
        with open(os.path.join(RUNS_DIR, run, "summary.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None  # run still in progress, or it died before writing a summary


def ok(r):
    """The judge's verdict where there is one."""
    return bool(r.get("judge") and r["judge"].get("correct"))


def disagree(r):
    """True when the judge and the keyword grader reached different verdicts."""
    return bool(r.get("judge")) and ok(r) != (r["verdict"] == "pass")


def attempt_file(r):
    """Reconstruct the runner's file name for a summary row (older runs have no repeat)."""
    base = re.sub(r"[^A-Za-z0-9.]+", "-", r["model"]) + "__" + r["scenario"]
    return base + (f"__r{r['repeat']}" if "repeat" in r else "") + ".json"


def index():
    rows = []
    for run in sorted((d for d in os.listdir(RUNS_DIR) if SAFE.match(d)), reverse=True):
        s = load_summary(run)
        if s is None:
            rows.append(f"<tr><td>{e(run)}</td><td>in progress or incomplete</td></tr>")
            continue
        models = list(dict.fromkeys(r["model"] for r in s))
        judged = any(r.get("judge") for r in s)  # judged runs are scored by the judge

        def passes(m):
            return sum(1 for r in s if r["model"] == m and (ok(r) if judged else r["verdict"] == "pass"))
        score = ", ".join(f"{e(m)} {passes(m)}/{sum(1 for r in s if r['model'] == m)}" for m in models)
        score += " (judge)" if judged else " (keywords)"
        rows.append(f"<tr><td><a href='/run/{e(run)}'>{e(run)}</a></td><td>{score}</td></tr>")
    return page("Gym runs", "<table><tr><th>run</th><th>passes</th></tr>" + "".join(rows) + "</table>")


def run_page(run):
    s = load_summary(run)
    if s is None:
        return None
    models = list(dict.fromkeys(r["model"] for r in s))
    scenarios = list(dict.fromkeys(r["scenario"] for r in s))
    out = "<p><a href='/'>all runs</a></p><table><tr><th>scenario</th>" + "".join(f"<th>{e(m)}</th>" for m in models)
    for sc in scenarios:
        out += f"</tr><tr><td>{e(sc)}</td>"
        for m in models:
            cells = [r for r in s if r["model"] == m and r["scenario"] == sc]
            out += "<td>" + "".join(
                f"<a class=v style='background:{COLOURS.get(r['verdict'], '#444')};"
                f"{'outline:2px solid #fff' if disagree(r) else ''}' title='{e(r['verdict'])}"
                f"{', judge: ' + ('correct' if ok(r) else 'incorrect') if r.get('judge') else ''}, "
                f"{r['turns']} turns' href='/run/{e(run)}/{e(attempt_file(r))}'>{e(r['verdict'][0].upper())}</a>"
                for r in cells) + "</td>"
    legend = " ".join(f"<span class=v style='background:{c}'>{e(v)}</span>" for v, c in COLOURS.items())
    note = "<p>Colour is the keyword grader's verdict. A white outline marks an attempt the judge scored differently.</p>"
    return page(f"Run {run}", out + f"</tr></table><p>{legend}</p>" + (note if any(r.get("judge") for r in s) else ""))


def attempt_page(run, fname):
    try:
        with open(os.path.join(RUNS_DIR, run, fname)) as f:
            r = json.load(f)
    except (OSError, ValueError):
        return None
    out = (f"<p><a href='/run/{e(run)}'>back to run</a></p><p>{e(r['model'])} on <b>{e(r['scenario'])}</b>: "
           f"<span class=v style='background:{COLOURS.get(r['verdict'], '#444')}'>{e(r['verdict'])}</span> "
           f"{r['turns']} turns, {r['tool_calls']} tool calls, {r['seconds']}s</p>")
    if r.get("judge"):
        out += (f"<p>Judge: <b>{'correct' if ok(r) else 'incorrect'}</b>. {e(str(r['judge'].get('reason', '')))}</p>")
    if r.get("served_by"):
        out += f"<p>Some turns were answered by a fallback model: {e(', '.join(r['served_by']))}</p>"
    if r.get("answer"):
        out += f"<div class='m assistant'><div class=role>submitted</div><pre>{e(json.dumps(r['answer'], indent=1))}</pre></div>"
    for m in r["transcript"]:
        role = m.get("role", "?")
        body = f"<pre>{e(m.get('content') or '')}</pre>" if m.get("content") else ""
        for call in m.get("tool_calls") or []:
            fn = call.get("function", {})
            body += f"<pre class=call>{e(str(fn.get('name')))}({e(json.dumps(fn.get('arguments')))})</pre>"
        label = role + (f": {m['tool_name']}" if m.get("tool_name") else "")
        out += f"<div class='m {e(role)}'><div class=role>{e(label)}</div>{body}</div>"
    return page(f"{r['model']} / {r['scenario']}", out)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parts = [p for p in self.path.split("?")[0].split("/") if p]
        body = None
        if not parts:
            body = index()
        elif parts[0] == "run" and len(parts) in (2, 3) and all(SAFE.match(p) for p in parts[1:]):
            body = run_page(parts[1]) if len(parts) == 2 else attempt_page(parts[1], parts[2])
        data = (body or page("Not found", "<p><a href='/'>all runs</a></p>")).encode()
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):  # one log line per page view is noise
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
