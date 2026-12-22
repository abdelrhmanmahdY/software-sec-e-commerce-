"""SecureShop Red Team scanner: a one-page local UI over the team's test scripts.

    python red_team/scanner/server.py      ->  http://127.0.0.1:8787

Listens on 127.0.0.1 only and scans only a local SecureShop.
"""
import json
import os
import secrets
import subprocess
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from checks import ACCOUNTS, CHECKS, require_local, run_check

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
REPORTS = ROOT / "red_team" / "evidence" / "scanner"
PORT = 8787
TOKEN = secrets.token_urlsafe(24)  # stops other web pages from starting a scan

IN_CONTAINER = ["docker", "compose", "exec", "-T", "web", "python"]
LIVE = "red_team/live_tests/"

# id -> (title, command)
SCRIPTS = {
    "regression": ("Live regression (run_regression.py)", [sys.executable, LIVE + "run_regression.py"]),
    "naive": ("Naive Shop attacks V1-V7", [sys.executable, LIVE + "run_naive_suite.py"]),
    "unit": ("Project unit tests (in container)",
             ["docker", "compose", "exec", "-T", "-e", "SECURE_SSL_REDIRECT=False", "web",
              "python", "manage.py", "test"]),
    "mfa": ("Registration and MFA verifier (in container)",
            IN_CONTAINER + [LIVE + "verify_inmemory_security.py"]),
    "totp": ("TOTP IP lockout verifier (in container)",
             IN_CONTAINER + [LIVE + "verify_inmemory_totp_ip_lockout.py"]),
    "workflows": ("Workflow verifier (in container)",
                  IN_CONTAINER + [LIVE + "verify_inmemory_workflows.py"]),
    "static": ("Bandit + pip-audit (needs both installed)",
               [sys.executable, LIVE + "run_static_analysis.py"]),
    "browser_demo": ("Live browser demo - visible window (needs playwright installed)",
                      [sys.executable, "red_team/scanner/browser_demo.py"]),
}

state = {"running": False, "log": [], "findings": [], "report": None}
lock = threading.Lock()


def log(line):
    state["log"].append(f"{datetime.now():%H:%M:%S}  {line}")


def script_env(base):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", SECURESHOP_URL=base,
               SECURESHOP_TEST_ENVIRONMENT="disposable",
               SECURESHOP_LIVE_TESTS_AUTHORIZED="I AUTHORIZE TESTS ON DISPOSABLE LOCAL CLONE")
    for role, account in (("CUSTOMER", "customer"), ("ADMIN", "admin")):
        env[f"SECURESHOP_TEST_{role}_USER"], env[f"SECURESHOP_TEST_{role}_PASSWORD"] = ACCOUNTS[account]
    env["SECURESHOP_TEST_STAFF_USER"], env["SECURESHOP_TEST_STAFF_PASSWORD"] = "staff", "Staff!2026#Secure"
    return env


def run_script(script_id, base):
    title, command = SCRIPTS[script_id]
    log(f"--- script: {title} ---")
    process = subprocess.Popen(command, cwd=ROOT, env=script_env(base), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace")
    timer = threading.Timer(600, process.kill)
    timer.start()
    try:
        for line in process.stdout:
            if " AUDIT action=" not in line:
                log(line.rstrip())
        code = process.wait()
    finally:
        timer.cancel()
    log(f"--- {title}: exit code {code} ---")
    state["findings"].append({
        "id": script_id, "title": title, "category": "Team script", "severity": "",
        "verdict": {0: "PASSED", 2: "NOT TESTED"}.get(code, "FAILED"),
        "detail": f"Exit code {code}. Full output is in the log.", "fix": "", "steps": [],
    })


def write_report(base):
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"scan_{datetime.now():%Y%m%d_%H%M%S}.md"
    lines = ["# SecureShop Red Team scan", "", f"- Target: {base}",
             f"- Date: {datetime.now():%Y-%m-%d %H:%M}", "",
             "| Check | Category | Severity | Verdict | Result |", "|---|---|---|---|---|"]
    for f in state["findings"]:
        severity = f["severity"] if f["verdict"] == "VULNERABLE" else "-"
        detail = f["detail"].replace("|", "/")
        lines.append(f"| {f['title']} | {f['category']} | {severity} | {f['verdict']} | {detail} |")
    for f in state["findings"]:
        if not f["steps"]:
            continue
        lines += ["", f"## {f['title']} - {f['verdict']}", "", f["detail"]]
        if f["verdict"] == "VULNERABLE" and f["fix"]:
            lines += ["", f"Suggested fix: {f['fix']}"]
        lines += ["", "```"]
        for s in f["steps"]:
            lines.append(f"{s['method']} {s['path']} {s['sent']} -> {s['status']}  {s['note']}".rstrip())
            if s["received"]:
                lines.append("    " + s["received"].replace("\n", " ").replace("```", "'''"))
        lines.append("```")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path.relative_to(ROOT).as_posix()


def scan(base, checks, scripts):
    try:
        for check in CHECKS:
            if check[0] in checks:
                log(f"check: {check[1]} ...")
                result = run_check(base, check)
                state["findings"].append(result)
                for s in result["steps"]:
                    log(f"   {s['method']} {s['path']} -> {s['status']}")
                log(f"   => {result['verdict']}: {result['detail']}")
        for script_id in SCRIPTS:
            if script_id in scripts:
                run_script(script_id, base)
        state["report"] = write_report(base)
        log(f"report saved: {state['report']}")
    except Exception as error:
        log(f"scan stopped: {type(error).__name__}: {error}")
    finally:
        state["running"] = False


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, kind="application/json"):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def local_host(self):  # blocks DNS rebinding
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def do_GET(self):
        if not self.local_host():
            return self.send(403, "{}")
        if self.path == "/":
            page = (HERE / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", TOKEN)
            return self.send(200, page, "text/html")
        if self.path == "/api/options":
            return self.send(200, json.dumps({
                "checks": [{"id": c[0], "title": c[1], "category": c[2]} for c in CHECKS],
                "scripts": [{"id": k, "title": v[0]} for k, v in SCRIPTS.items()],
            }))
        if self.path == "/api/status":
            return self.send(200, json.dumps(state))
        self.send(404, "{}")

    def do_POST(self):
        if not self.local_host() or self.path != "/api/scan" or self.headers.get("X-Scanner-Token") != TOKEN:
            return self.send(403, "{}")
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 10_000)))
            base = require_local(str(body.get("target", "")))
            checks, scripts = set(body.get("checks", [])), set(body.get("scripts", []))
        except (ValueError, TypeError, AttributeError) as error:
            return self.send(400, json.dumps({"error": str(error)}))
        with lock:
            if state["running"]:
                return self.send(409, json.dumps({"error": "A scan is already running."}))
            state.update(running=True, log=[], findings=[], report=None)
        threading.Thread(target=scan, args=(base, checks, scripts), daemon=True).start()
        self.send(202, "{}")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print(f"Scanner UI: http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
