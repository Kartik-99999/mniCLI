"""Self-contained, CSP-pinned HTML report renderer for `omnicli export`."""

from __future__ import annotations

import base64
import hashlib
import html
import re
from typing import Any, Dict, List, Optional

from omnicli.commands._export_gather import (
    TOKEN_NOTE,
    _as_list,
    _attempt_label,
    _followup_title,
    _k,
    _md_prose,
    _s,
    _short_time,
    fmt_duration,
)

CSS = """
*,*::before,*::after{box-sizing:border-box}
:root{
  --bg:#f6f7f9;--surface:#ffffff;--surface-2:#f1f3f6;--text:#1b1f24;--muted:#5d6878;--border:#dde2e8;
  --accent:#4f46e5;--code-bg:#f2f4f7;
  --ok-bg:#e1f5e8;--ok-fg:#13652f;--bad-bg:#fde7e7;--bad-fg:#a8261c;--warn-bg:#fff0d4;--warn-fg:#7d4a00;
  --run-bg:#e1ebff;--run-fg:#1c47c4;--idle-bg:#eceff3;--idle-fg:#4a5361;
}
@media (prefers-color-scheme: dark){
  :root{
    --bg:#0e1014;--surface:#161a20;--surface-2:#1c2129;--text:#e5e8ec;--muted:#9aa4b1;--border:#2a303a;
    --accent:#9a9cff;--code-bg:#0b0d11;
    --ok-bg:#123321;--ok-fg:#86e3a8;--bad-bg:#3b1717;--bad-fg:#ffa39b;--warn-bg:#382a0e;--warn-fg:#f3c870;
    --run-bg:#15244a;--run-fg:#9cbaff;--idle-bg:#252a33;--idle-fg:#b6bec9;
  }
}
html{-webkit-text-size-adjust:100%;text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);
  font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
  overflow-wrap:break-word}
.wrap{max-width:980px;margin:0 auto;padding:28px 16px 56px}
h1,h2,h3{line-height:1.25;letter-spacing:-.01em}
h1{font-size:clamp(24px,5.5vw,34px);margin:4px 0 10px;overflow-wrap:anywhere}
h2{font-size:19px;margin:0 0 12px}
section{margin:32px 0}
.eyebrow{margin:0;font-size:12px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
.goal{margin:0 0 14px;font-size:17px;white-space:pre-wrap;overflow-wrap:anywhere}
.muted{color:var(--muted)}
.small{font-size:13px}
.outcome{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.note{background:var(--run-bg);color:var(--run-fg);border-radius:10px;padding:10px 14px;margin:14px 0 0}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-top:22px}
.stat{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:12px 14px;min-width:0}
.stat .k{font-size:12px;letter-spacing:.05em;text-transform:uppercase;color:var(--muted)}
.stat .v{font-size:20px;font-weight:650;margin-top:2px;overflow-wrap:anywhere}
.stat .s{font-size:12px;color:var(--muted);margin-top:2px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:14px 16px}
.prose{white-space:pre-wrap;overflow-wrap:anywhere}
code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace}
code{font-size:.88em;background:var(--code-bg);border:1px solid var(--border);padding:.05em .35em;border-radius:5px;
  overflow-wrap:anywhere}
pre{background:var(--code-bg);border:1px solid var(--border);border-radius:8px;padding:12px 14px;margin:8px 0;
  font-size:13px;line-height:1.5;white-space:pre-wrap;overflow-wrap:anywhere;overflow-x:auto}
pre code{background:none;border:0;padding:0;font-size:inherit}
pre.log{max-height:520px;overflow:auto}
.table-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch;background:var(--surface);border:1px solid var(--border);
  border-radius:12px;max-width:100%}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{padding:9px 12px;text-align:left;vertical-align:top;border-bottom:1px solid var(--border)}
th{background:var(--surface-2);color:var(--muted);font-size:12px;font-weight:600;letter-spacing:.04em;
  text-transform:uppercase;white-space:nowrap}
tbody tr:last-child td{border-bottom:0}
tfoot td{border-top:1px solid var(--border);border-bottom:0;font-weight:600}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td.nowrap{white-space:nowrap}
td.wide{min-width:14em}
td a{color:inherit;text-decoration:none;border-bottom:1px dotted var(--muted)}
.pill{display:inline-block;padding:1px 10px;border-radius:999px;font-size:12px;font-weight:600;line-height:1.7;
  white-space:nowrap;background:var(--idle-bg);color:var(--idle-fg)}
.pill.ok{background:var(--ok-bg);color:var(--ok-fg)}
.pill.bad{background:var(--bad-bg);color:var(--bad-fg)}
.pill.warn{background:var(--warn-bg);color:var(--warn-fg)}
.pill.run{background:var(--run-bg);color:var(--run-fg)}
details.task{background:var(--surface);border:1px solid var(--border);border-radius:12px;margin:10px 0;overflow:hidden}
details.task>summary{cursor:pointer;list-style:none;display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;
  padding:12px 16px}
details.task>summary::-webkit-details-marker{display:none}
details.task>summary::before{content:"\\25B8";color:var(--muted);transition:transform .15s ease}
details.task[open]>summary::before{transform:rotate(90deg)}
details.task[open]>summary{border-bottom:1px solid var(--border)}
details.task>summary:focus-visible{outline:2px solid var(--accent);outline-offset:-2px}
.tid{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;color:var(--muted)}
.ttitle{font-weight:600;flex:1 1 12em;min-width:0;overflow-wrap:anywhere}
.tmeta{font-size:13px;color:var(--muted);white-space:nowrap}
.task-body{padding:14px 16px 16px}
.task-body h4{margin:16px 0 6px;font-size:13px;letter-spacing:.04em;text-transform:uppercase;color:var(--muted)}
.task-body h4:first-child{margin-top:0}
dl.kv{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:4px 16px;margin:0;font-size:14px}
dl.kv dt{color:var(--muted)}
dl.kv dd{margin:0;min-width:0;overflow-wrap:anywhere}
ol.attempts{margin:0;padding-left:22px}
ol.attempts>li{margin:8px 0}
.attempt-head{display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center}
.feedback{margin:6px 0 0;padding:8px 12px;border-left:3px solid var(--border);color:var(--text);
  white-space:pre-wrap;overflow-wrap:anywhere;font-size:14px}
details.log{margin:8px 0}
details.log>summary{cursor:pointer;font-size:13px;color:var(--muted)}
ul.issues{margin:0;padding-left:20px}
ul.issues li{margin:4px 0;overflow-wrap:anywhere}
footer{margin-top:40px;padding-top:16px;border-top:1px solid var(--border);font-size:13px;color:var(--muted);
  overflow-wrap:anywhere}
@media (max-width:480px){
  body{font-size:14px}
  .wrap{padding-top:20px}
  .stat .v{font-size:18px}
  th,td{padding:8px 10px}
  details.task>summary,.task-body{padding-left:12px;padding-right:12px}
}
"""


def _e(v: Any) -> str:
    return html.escape(_s(v), quote=True)


def _pill_class(status: str) -> str:
    s = _s(status).lower()
    if s in ("done", "approved", "complete", "ok"):
        return "ok"
    if s in ("failed", "error") or s.startswith("agent error"):
        return "bad"
    if s in ("revise", "incomplete", "stopped"):
        return "warn"
    if s in ("running", "planning"):
        return "run"
    return "idle"


def _pill(text: str, cls: Optional[str] = None) -> str:
    return f'<span class="pill {cls or _pill_class(text)}">{_e(text)}</span>'


def _anchor(task_id: str) -> str:
    return "task-" + (re.sub(r"[^A-Za-z0-9_-]+", "-", _s(task_id)).strip("-") or "x")


def _html_outcome_pill(data: Dict) -> str:
    if data["complete"]:
        return _pill("Complete", "ok")
    if data.get("alive"):
        return _pill("Running", "run")
    if data["phase"] == "failed":
        return _pill("Failed", "bad")
    return _pill("Incomplete", "warn")


def render_html(data: Dict) -> str:
    """Render gathered run snapshot to a single self-contained HTML report."""
    final = data["final"]
    c = data["counts"]
    u = data["usage"]
    title = f"{data['project_name']} - OmniCLI team run"
    parts: List[str] = []
    add = parts.append

    add("<!doctype html>")
    add('<html lang="en">')
    add("<head>")
    add('<meta charset="utf-8">')
    add('<meta name="viewport" content="width=device-width, initial-scale=1">')
    add('<meta name="color-scheme" content="light dark">')
    # Self-contained by design: nothing may load from anywhere, no script runs, style hash pinned.
    css_hash = base64.b64encode(hashlib.sha256(CSS.encode("utf-8")).digest()).decode("ascii")
    add(f"<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; script-src 'none'; "
        f"object-src 'none'; base-uri 'none'; form-action 'none'; style-src 'sha256-{css_hash}'\">")
    add(f'<meta name="generator" content="omnicli export v{_e(data["export"]["version"])}">')
    add(f"<title>{_e(title)}</title>")
    add(f"<style>{CSS}</style>")
    add("</head>")
    add("<body>")
    add('<main class="wrap">')

    add("<header>")
    add('<p class="eyebrow">OmniCLI team run</p>')
    add(f"<h1>{_e(data['project_name'])}</h1>")
    if data["goal"]:
        add(f'<p class="goal">{_e(data["goal"].strip())}</p>')
    add(f'<div class="outcome">{_html_outcome_pill(data)}'
        f'<span class="muted small">phase {_e(data["phase"])} · {_e(data["round"])} round(s) · '
        f'<code>{_e(data["dir"])}</code></span></div>')
    if data.get("alive"):
        add('<p class="note small">This run is still in progress - this export is a snapshot.</p>')

    sub_bits = [f"{c.get(k)} {k}" for k in ("failed", "skipped", "running", "pending") if c.get(k)]
    tot = u["totals"]
    tokens = tot["est_tokens_in"] + tot["est_tokens_out"]
    stats = [
        ("Tasks done", f"{c.get('done', 0)}/{c.get('total', 0)}", ", ".join(sub_bits) or "nothing failed"),
        ("Duration", fmt_duration(data["duration_sec"]), f"started {_short_time(data['started_at'])}"),
        ("Lead", data["lead"] or "-", "plans and reviews"),
        ("Workers", ", ".join(data["workers"]) or "-", f"{len(data['workers'])} AI CLI(s)"),
        ("AI calls", str(tot["calls"]), f"~{_k(tokens)} tokens (estimated)"),
    ]
    add('<div class="stats">')
    for k, v, s in stats:
        add(f'<div class="stat"><div class="k">{_e(k)}</div><div class="v">{_e(v)}</div>'
            f'<div class="s">{_e(s)}</div></div>')
    add("</div>")
    add("</header>")

    if data["plan_summary"].strip():
        add(f'<section><h2>Approach</h2><div class="card prose">{_e(data["plan_summary"].strip())}</div></section>')
    if _s(final.get("summary")).strip():
        add(f'<section><h2>What was built</h2><div class="card prose">{_e(_s(final.get("summary")).strip())}</div>'
            f"</section>")
    if _s(final.get("how_to_run")).strip():
        add(f"<section><h2>How to run</h2><pre><code>{_e(_s(final.get('how_to_run')).strip())}</code></pre></section>")

    add("<section><h2>Tasks</h2>")
    if data["tasks"]:
        add('<div class="table-wrap"><table><thead><tr><th>ID</th><th>Task</th><th>Worker</th><th>Status</th>'
            '<th class="num">Tries</th><th class="num">Time</th><th>Commit</th></tr></thead><tbody>')
        for t in data["tasks"]:
            add(f'<tr><td class="nowrap"><a href="#{_anchor(t["id"])}">{_e(t["id"])}</a></td>'
                f'<td class="wide">{_e(t.get("title"))}</td>'
                f'<td class="nowrap">{_e(t.get("agent_used") or t.get("assignee") or "-")}</td>'
                f"<td>{_pill(t['status'])}</td>"
                f'<td class="num">{t["tries"]}</td>'
                f'<td class="num">{_e(fmt_duration(t.get("duration_sec")))}</td>'
                f'<td class="nowrap">{("<code>" + _e(t["commit"]) + "</code>") if _s(t.get("commit")) else "-"}</td>'
                f"</tr>")
        add("</tbody></table></div>")
    else:
        add('<p class="muted">No tasks were planned.</p>')
    add("</section>")

    if data["tasks"]:
        add("<section><h2>Task details</h2>")
        for t in data["tasks"]:
            parts.extend(_html_task(t))
        add("</section>")

    issues = final.get("remaining_issues") or []
    if issues:
        add('<section><h2>Remaining issues</h2><div class="card"><ul class="issues">')
        parts.extend(f"<li>{_e(i)}</li>" for i in issues)
        add("</ul></div></section>")
    followups = final.get("followup_tasks") or []
    if followups:
        add('<section><h2>Follow-up tasks proposed by the lead</h2><div class="card"><ul class="issues">')
        parts.extend(f"<li>{_e(_followup_title(f))}</li>" for f in followups)
        add("</ul></div></section>")

    add('<section><h2>Usage <span class="muted small">(estimated tokens)</span></h2>')
    if u["by_agent"]:
        add('<div class="table-wrap"><table><thead><tr><th>Agent</th><th class="num">Calls</th><th class="num">OK</th>'
            '<th class="num">Failed</th><th class="num">Time</th><th class="num">~Tokens in</th>'
            '<th class="num">~Tokens out</th></tr></thead><tbody>')
        for name, g in sorted(u["by_agent"].items(), key=lambda kv: -kv[1]["calls"]):
            add(f"<tr><td>{_e(name or '?')}</td><td class=\"num\">{g['calls']}</td><td class=\"num\">{g['ok']}</td>"
                f"<td class=\"num\">{g['failed']}</td><td class=\"num\">{_e(fmt_duration(g['seconds']))}</td>"
                f"<td class=\"num\">~{g['est_tokens_in']:,}</td><td class=\"num\">~{g['est_tokens_out']:,}</td></tr>")
        add(f"</tbody><tfoot><tr><td>Total</td><td class=\"num\">{tot['calls']}</td><td class=\"num\">{tot['ok']}</td>"
            f"<td class=\"num\">{tot['failed']}</td><td class=\"num\">{_e(fmt_duration(tot['seconds']))}</td>"
            f"<td class=\"num\">~{tot['est_tokens_in']:,}</td><td class=\"num\">~{tot['est_tokens_out']:,}</td>"
            f"</tr></tfoot></table></div>")
        kinds = ", ".join(f"{_md_prose(k or 'other')} {g['calls']}" for k, g in sorted(u["by_kind"].items()))
        add(f'<p class="muted small">Calls by kind: {_e(kinds)}. {_e(TOKEN_NOTE)}</p>')
    else:
        add('<p class="muted">No AI calls for this run were found in the usage ledger.</p>')
    add("</section>")

    g = data["git"]
    add("<section><h2>Git checkpoints</h2>")
    if not g["available"]:
        add('<p class="muted">git is not installed - no checkpoints listed.</p>')
    elif not g["repo"]:
        add('<p class="muted">The project is not a git repository - no checkpoints.</p>')
    elif not g["commits"]:
        add('<p class="muted">No commits yet.</p>')
    else:
        add('<div class="table-wrap"><table><thead><tr><th>Commit</th><th>Message</th><th>Author</th><th>Date</th>'
            "</tr></thead><tbody>")
        for cm in g["commits"]:
            add(f'<tr><td class="nowrap"><code>{_e(cm["hash"])}</code></td><td class="wide">{_e(cm["subject"])}</td>'
                f'<td class="nowrap">{_e(cm["author"])}</td><td class="nowrap">{_e(cm["date"])}</td></tr>')
        add("</tbody></table></div>")
        if g["truncated"]:
            add(f'<p class="muted small">Showing the newest {g["limit"]} commits; run <code>git log</code> '
                f"in the project for the rest.</p>")
    add("</section>")

    add(f"<footer>Exported {_e(data['export']['exported_at'])} by omnicli export v{_e(data['export']['version'])}. "
        f"Full prompts and agent output: <code>{_e(data['logs_dir'])}</code></footer>")
    add("</main>")
    add("</body>")
    add("</html>")
    return "\n".join(parts) + "\n"


def _html_task(t: Dict) -> List[str]:
    parts: List[str] = []
    add = parts.append
    open_attr = " open" if t["status"] == "failed" else ""
    worker = _s(t.get("agent_used") or t.get("assignee")) or "-"
    add(f'<details class="task" id="{_anchor(t["id"])}"{open_attr}>')
    add(f'<summary><span class="tid">{_e(t["id"])}</span><span class="ttitle">{_e(t.get("title"))}</span>'
        f'{_pill(t["status"])}<span class="tmeta">{_e(worker)} · {t["tries"]} tr{"y" if t["tries"] == 1 else "ies"} · '
        f'{_e(fmt_duration(t.get("duration_sec")))}</span></summary>')
    add('<div class="task-body">')

    rows = [("Worker", _e(worker)), ("Assigned to", _e(t.get("assignee") or "-")),
            ("Round", _e(t.get("round") or 1))]
    if _s(t.get("commit")):
        rows.append(("Commit", f"<code>{_e(t['commit'])}</code>"))
    deps = _as_list(t.get("depends_on"))
    if deps:
        rows.append(("Depends on", _e(", ".join(_s(x) for x in deps))))
    owns = _as_list(t.get("owns"))
    if owns:
        rows.append(("Owns", " ".join(f"<code>{_e(x)}</code>" for x in owns)))
    verify = _s(t.get("verify")).strip()
    rows.append(("Verify", f"<code>{_e(verify)}</code>" if verify else '<span class="muted">none</span>'))
    add('<dl class="kv">' + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>")

    for label, key in (("Instructions", "instructions"), ("Acceptance", "acceptance"), ("Result summary", "summary")):
        if _s(t.get(key)).strip():
            add(f'<h4>{label}</h4><div class="prose">{_e(_s(t.get(key)).strip())}</div>')
    if _s(t.get("review_note")).strip():
        add(f'<h4>Review note</h4><div class="prose">{_e(_s(t.get("review_note")).strip())}</div>')

    attempts = t.get("attempts") or []
    if attempts:
        add('<h4>Attempts</h4><ol class="attempts">')
        for i, at in enumerate(attempts, start=1):
            result = _s(at.get("result")) or "no result"
            short, _, rest = result.partition(": ") if result.startswith("agent error") else (result, "", "")
            meta = [_attempt_label(at)]
            if at.get("exit_code") is not None:
                meta.append(f"exit {at.get('exit_code')}")
            if at.get("duration_sec") is not None:
                meta.append(fmt_duration(at.get("duration_sec")))
            if at.get("files_changed") is not None:
                meta.append(f"{at.get('files_changed')} file(s) changed")
            if at.get("verify_exit") is not None:
                meta.append(f"verify exit {at.get('verify_exit')}")
            if at.get("at"):
                meta.append(_s(at.get("at")))
            add(f'<li><div class="attempt-head"><strong>{_e(at.get("agent") or "?")}</strong>{_pill(short)}'
                f'<span class="muted small">{_e(" · ".join(meta))}</span></div>')
            if rest:
                add(f'<div class="feedback">{_e(rest)}</div>')
            if _s(at.get("feedback")).strip():
                add(f'<div class="feedback">{_e(_s(at.get("feedback")).strip())}</div>')
            log = at.get("log")
            if isinstance(log, dict):
                if log.get("found"):
                    size = (f"truncated from {log['chars']:,} chars" if log.get("truncated")
                            else f"{log['chars']:,} chars")
                    add(f'<details class="log"><summary>Output log ({_e(size)})</summary>'
                        f'<pre class="log"><code>{_e(log.get("text", ""))}</code></pre></details>')
                else:
                    add(f'<p class="muted small">Output log not found ({_e(log.get("file"))}).</p>')
            add("</li>")
        add("</ol>")
    add("</div>")
    add("</details>")
    return parts
