"""Local animated office view for a live OmniCLI team run."""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from omnicli import paths, security
from omnicli.commands import status

NAMES = ["office"]

ASSETS = Path(__file__).with_name("office_assets")
SCENE_FILES = ["scene_office.js", "scene_cricket.js"]  # order = order in the scene picker
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _csp_hash(content: str) -> str:
    digest = hashlib.sha256(content.encode("utf-8")).digest()
    return "'sha256-{}'".format(base64.b64encode(digest).decode("ascii"))

PAGE_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OmniCLI Office</title>
<style>{css}</style>
</head>
<body>
<header>
  <div class="brand"><span class="logo" aria-hidden="true">🏢</span><div><h1>OmniCLI Office</h1><div id="project">Connecting to run…</div></div></div>
  <p id="goal"></p>
</header>
<main id="main">
  <div class="bar">
    <span class="pill live" id="phase" role="status" aria-live="polite">Loading…</span><span class="pill" id="progress"></span><span class="pill" id="refresh">Live</span>
    <button type="button" class="pill ctrl-btn" id="pause-btn" aria-pressed="false">Pause</button>
    <label class="pill" for="scene">Scene <select id="scene"></select></label>
    <div class="legend" aria-hidden="true"><span style="--c:var(--working)">working</span><span style="--c:var(--reviewing)">checking work</span><span style="--c:var(--waiting)">waiting</span><span style="--c:var(--free)">free</span><span style="--c:var(--blocked)">blocked</span></div>
  </div>
  <div class="banner" id="banner" role="alert" hidden></div>
  <div class="stage-wrap"><div class="stage" id="stage"></div></div>
  <section class="roster-wrap" aria-labelledby="roster-heading"><h2 id="roster-heading">Who's doing what</h2><ul class="roster" id="roster"></ul></section>
</main>
<footer>Local view · updates every second · add <code>#demo</code> to the address to preview every state · it stops when the omnicli chat or command that started it ends</footer>
{scripts}
<script>OmniOffice.start();</script>
</body>
</html>"""


def build_page_with_csp():
    """Return (html, csp_header_value) with strict SHA-256 script hashes (style-src permits dynamic scene styles)."""
    css = (ASSETS / "office.css").read_text(encoding="utf-8")
    if "</style" in css.lower():
        raise ValueError("office asset office.css must not contain a closing style tag")
    script_hashes = []
    scripts = []
    for name in ["base.js"] + SCENE_FILES:
        js = (ASSETS / name).read_text(encoding="utf-8")
        if "</script" in js.lower():
            raise ValueError("office asset {} must not contain a closing script tag".format(name))
        script_hashes.append(_csp_hash(js))
        scripts.append("<script>{}</script>".format(js))
    boot_js = "OmniOffice.start();"
    script_hashes.append(_csp_hash(boot_js))
    html = PAGE_TEMPLATE.replace("{css}", css).replace("{scripts}", "\n".join(scripts))
    csp = (
        "default-src 'none'; "
        f"script-src {' '.join(script_hashes)}; "
        "style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'; object-src 'none'"
    )
    return html, csp


def build_page() -> str:
    """The whole page as one document: CSS and JS are inlined (the CSP uses exact SHA-256 hashes)."""
    return build_page_with_csp()[0]


OFFICE_HTML, OFFICE_CSP = build_page_with_csp()


def add_parser(subparsers):
    parser = subparsers.add_parser(
        "office",
        help="Open an animated local office for a team run",
        description="Serve a private, loopback-only animated dashboard following a live or saved OmniCLI team run.",
        epilog="examples:\n  omnicli office -d ./my-app\n  omnicli office --port 0 --no-browser",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("ref", nargs="?", help="Run number, project path, name, or goal fragment")
    parser.add_argument("-d", "--dir", help="Project directory of the run")
    parser.add_argument("--port", type=int, default=8765, help="Local web port (default: 8765; 0 chooses one)")
    parser.add_argument("--no-browser", action="store_true", help="Print the URL without opening a browser")
    parser.set_defaults(func=handler)


KEY_HEADER = "X-OmniCLI-Key"


def access_key():
    """Owner-only access secret in ~/.omnicli/office_key (reused safely via atomic 0o600 write)."""
    path = paths.omni_home() / "office_key"
    try:
        if path.exists():
            security.verify_owner_and_perms(path, fix_perms=True, allow_missing=False)
            raw, _t, _s = security.safe_read_text(path, max_bytes=256, reject_symlinks=True, allow_missing=False)
            key = raw.strip()
            if len(key) >= 32 and re.fullmatch(r"[A-Za-z0-9_-]+", key):
                return key
    except (OSError, security.SecurityError):
        pass
    key = secrets.token_urlsafe(32)
    security.atomic_write_text(path, key, mode=0o600, private_parent=True)
    return key


def page_url(port, key):
    # the key rides in the #fragment: browsers never send it to any server, logs or Referer headers
    return "http://127.0.0.1:{}/#key={}".format(port, key)


def redact(text):
    """Hide credentials, API keys, tokens, and DSN passwords shown in the office dashboard."""
    return security.redact_secrets(text, redact_paths=False, redact_emails=False)


def _valid_local_host(raw_host: str) -> bool:
    if not raw_host:
        return False
    value = raw_host.strip().lower()
    if value.startswith("["):
        if "]" not in value:
            return False
        host_part, _, rest = value[1:].partition("]")
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return False
        return host_part in ALLOWED_HOSTS
    if ":" in value:
        host_part, port_part = value.rsplit(":", 1)
        if not port_part.isdigit():
            return False
        return host_part in ALLOWED_HOSTS
    return value in ALLOWED_HOSTS


def _valid_loopback_origin(origin: str) -> bool:
    try:
        parsed = urlsplit(origin.strip())
    except ValueError:
        return False
    return parsed.scheme == "http" and (parsed.hostname or "").lower() in ALLOWED_HOSTS


def _handler_for(project_dir, fallback=None, key=None):
    """project_dir may be a path or a zero-argument callable returning one (or None), so a long-lived
    server (the one chat starts) can follow the chat's current project. Fail closed if key is absent."""
    expected_key = key if isinstance(key, str) and len(key) >= 16 else ""

    def current_project():
        return project_dir() if callable(project_dir) else project_dir

    class OfficeHandler(BaseHTTPRequestHandler):
        timeout = 5.0

        def do_GET(self):
            # Only answer requests addressed to loopback with a valid host header.
            if not _valid_local_host(self.headers.get("Host") or ""):
                self.send_response(403)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Forbidden")
                return
            origin = self.headers.get("Origin")
            if origin and not _valid_loopback_origin(origin):
                self.send_response(403)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Forbidden")
                return
            fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if fetch_site and fetch_site not in ("same-origin", "none"):
                self.send_response(403)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Forbidden")
                return
            path = urlsplit(self.path).path
            if path == "/favicon.ico":  # browsers ask for it; answer quietly instead of a console 404
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path in ("/", "/index.html"):
                payload = OFFICE_HTML.encode("utf-8")
                content_type = "text/html; charset=utf-8"
                code = 200
            elif path == "/snapshot" and (
                not expected_key
                or not hmac.compare_digest(
                    (self.headers.get(KEY_HEADER) or "").encode("utf-8"),
                    expected_key.encode("utf-8"),
                )
            ):
                payload = json.dumps({"error": "locked: open the link printed in your terminal"}).encode("utf-8")
                content_type = "application/json; charset=utf-8"
                code = 403
            elif path == "/snapshot":
                project = current_project()
                snapshot = read_snapshot(project) if project is not None else None
                if snapshot is None and fallback is not None:
                    try:
                        snapshot = fallback(project)
                    except Exception:
                        snapshot = None
                if snapshot is None:
                    payload = json.dumps({"error": "Run state is unavailable"}).encode("utf-8")
                    content_type = "application/json; charset=utf-8"
                    code = 503
                else:
                    snapshot = security.redact_structure(snapshot, redact_paths=False, redact_emails=False)
                    payload = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
                    content_type = "application/json; charset=utf-8"
                    code = 200
            else:
                payload = b"Not found"
                content_type = "text/plain; charset=utf-8"
                code = 404
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            self.send_header("Content-Security-Policy", OFFICE_CSP)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, _format, *_args):
            return

    return OfficeHandler


def read_snapshot(project_dir):
    state = status.runs.load_state(project_dir)
    if state is None:
        return None
    snap = status.to_json(status.build_snapshot(project_dir, state))
    return security.redact_structure(snap, redact_paths=False, redact_emails=False)


def idle_snapshot(project_dir, lead, workers):
    """What the office shows before any team run: the team at rest, waiting for a task."""
    agents = []
    for role, name in [("lead", lead)] + [("worker", w) for w in workers]:
        if name and name not in [a["id"] for a in agents]:
            agents.append({"id": name, "role": role, "status": "idle", "progress": {"done": 0, "total": 0},
                           "current_tasks": [], "latest_output": "", "reviewing_task": None,
                           "blockers": [], "completed_work": []})
    name = Path(project_dir).name if project_dir else "No project yet"
    return {"project_name": name, "dir": str(project_dir or ""), "phase": "idle", "alive": False,
            "goal": "No team run yet. Ask in the chat (for example \"build a todo app with tests\") "
                    "and the team gets to work here.",
            "counts": {"done": 0, "failed": 0, "running": 0, "pending": 0, "total": 0}, "agents": agents}


def start_background(project_dir, port=0, fallback=None, key=None):
    """Start a daemon-thread office server and return (server, local URL with the access key)."""
    key = key or access_key()
    server = ThreadingHTTPServer(("127.0.0.1", port), _handler_for(project_dir, fallback, key))
    server.office_key = key
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    thread.start()
    return server, page_url(server.server_address[1], key)


DEFAULT_PORT = 8765


def start_preferred(project_dir, fallback=None, port=DEFAULT_PORT):
    """Like start_background, but on the usual port when it's free (a stable, bookmarkable link);
    another free port when it's taken (e.g. a second chat is open)."""
    try:
        return start_background(project_dir, port=port, fallback=fallback)
    except OSError:
        return start_background(project_dir, port=0, fallback=fallback)


def handler(args):
    if args.port < 0 or args.port > 65535:
        print("Office error: --port must be between 0 and 65535", file=sys.stderr)
        return 2
    project_dir, problem = status.resolve_run(getattr(args, "ref", None), getattr(args, "dir", None))
    if project_dir is None:
        print(problem, file=sys.stderr)
        return 1
    try:
        key = access_key()
        server = ThreadingHTTPServer(("127.0.0.1", args.port), _handler_for(project_dir, key=key))
    except OSError as ex:
        print("Office error: could not start local server: {}".format(ex), file=sys.stderr)
        return 1
    server.daemon_threads = True
    url = page_url(server.server_address[1], key)
    print("OmniCLI Office: {}".format(url), flush=True)
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except (webbrowser.Error, OSError) as ex:
            print("Note: could not open browser automatically ({}); open the URL above directly.".format(ex),
                  file=sys.stderr)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nOffice closed.")
    finally:
        server.server_close()
    return 0
