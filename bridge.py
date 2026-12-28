#!/usr/bin/env python3
"""
agent-bridge — zero-dependency local terminal bridge for Orca / Herdr (hc) / iTerm2.

- Binds strictly to 127.0.0.1 by default (expose safely through a tunnel such as
  `tailscale funnel --bg 8765` or `cloudflared tunnel --url http://127.0.0.1:8765`).
- Requires `Authorization: Bearer <token>` on every endpoint except `GET /health`.
- The token is read from `BRIDGE_TOKEN`, or `BRIDGE_TOKEN_FILE`, or
  `~/.config/agent-bridge/token` (in that order).
- Python 3 standard library only — no third-party dependencies.

Endpoints:
  GET  /health    -> {"ok": true, "service": "agent-bridge", "version": "...", "backends": {...}}
  GET  /sessions  -> lists terminal sessions for the active/preferred backend
  POST /read      -> {"backend": "orca|herdr|iterm2", "target": "..."}
  POST /send      -> {"backend": "...", "action": "launch|send", "target": "...", "text": "..."}

Usage:
  BRIDGE_TOKEN=$(openssl rand -hex 24) python3 bridge.py
  # or, after running install.sh:
  agent-bridge status
"""
from __future__ import annotations

import hmac
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

__version__ = "0.1.0"

HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("BRIDGE_PORT", "8765"))
TIMEOUT_S = int(os.environ.get("BRIDGE_TIMEOUT", "20"))
MAX_BODY_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_TOKEN_FILE = os.path.join(os.path.expanduser("~"), ".config", "agent-bridge", "token")

# Guardrail against obviously destructive shell commands sent to a terminal.
# This is a safety filter, NOT a sandbox: keep the Bearer token private.
BLOCKED_PATTERNS = [
    r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+/(\s|$|\*)",
    r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+/(\s|$|\*)",
    r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(~|\$HOME|\*)(\s|$|/)",
    r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+(~|\$HOME|\*)(\s|$|/)",
    r"\bsudo\s+rm\b",
    r"\bmkfs\b",
    r"\bdd\s+if=",
    r"\bdiskutil\s+(erase|reformat)",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bpoweroff\b",
    r"\bhalt\b",
    r":\(\)\s*\{\s*:\|:&\s*\};:",
    r">\s*/dev/sd[a-z]",
    r"\bchmod\s+-R\s+777\s+/(\s|$)",
]

VALID_BACKENDS = ("orca", "herdr", "iterm2")


def load_token() -> str:
    """Resolve the bridge token: env var first, then token file."""
    env_token = os.environ.get("BRIDGE_TOKEN", "").strip()
    if env_token:
        return env_token
    token_file = os.environ.get("BRIDGE_TOKEN_FILE", "").strip() or DEFAULT_TOKEN_FILE
    try:
        with open(token_file, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


TOKEN = load_token()


def detect_backends() -> dict[str, str | None]:
    """Return the resolved executable path for each supported terminal backend."""
    return {
        "orca": shutil.which("orca") or shutil.which("orca-ide"),
        "herdr": shutil.which("hc") or shutil.which("herdr"),
        "iterm2": shutil.which("osascript"),
    }


def is_safe_text(text: str) -> bool:
    for pat in BLOCKED_PATTERNS:
        if re.search(pat, text, re.IGNORECASE):
            return False
    return True


def run_cmd(args: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {TIMEOUT_S}s"
    except OSError as exc:
        return 127, "", str(exc)


def applescript_string(text: str) -> str:
    """Quote text as an AppleScript string literal (keeps Unicode intact)."""
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def pick_backend(preferred: str | None) -> tuple[str | None, str | None, str | None]:
    """
    Resolve which backend to use.
    Returns (name, executable, error_message).
    """
    backends = detect_backends()
    if preferred:
        if preferred not in VALID_BACKENDS:
            return None, None, f"Unknown backend '{preferred}'. Use one of: {', '.join(VALID_BACKENDS)}."
        exe = backends.get(preferred)
        if not exe:
            return None, None, f"Backend '{preferred}' is not installed (executable not found)."
        return preferred, exe, None
    for name in VALID_BACKENDS:
        if backends.get(name):
            return name, backends[name], None
    return None, None, "No supported backend found (orca / hc / herdr / osascript)."


def list_sessions(preferred: str | None = None) -> dict:
    name, exe, err = pick_backend(preferred)
    if not name or not exe:
        return {"backend": None, "ok": False, "error": err}
    if name == "orca":
        rc, out, e = run_cmd([exe, "terminal", "list", "--worktree", "active", "--json"])
        return {"backend": "orca", "ok": rc == 0, "stdout": out, "stderr": e}
    if name == "herdr":
        rc, out, e = run_cmd([exe, "ls"])
        return {"backend": "herdr", "ok": rc == 0, "stdout": out, "stderr": e}
    script = 'tell application "iTerm2" to get name of every session of current window'
    rc, out, e = run_cmd([exe, "-e", script])
    return {"backend": "iterm2", "ok": rc == 0, "stdout": out, "stderr": e}


def read_session(backend: str | None, target: str) -> dict:
    name, exe, err = pick_backend(backend)
    if not name or not exe:
        return {"ok": False, "error": err}
    if name == "orca":
        args = [exe, "terminal", "read"]
        if target:
            args += ["--terminal", target]
        args += ["--screen", "--json"]
        rc, out, e = run_cmd(args)
        return {"backend": "orca", "ok": rc == 0, "stdout": out, "stderr": e}
    if name == "herdr":
        rc, out, e = run_cmd([exe, "read", target or "work", "--lines", "100"])
        return {"backend": "herdr", "ok": rc == 0, "stdout": out, "stderr": e}
    script = 'tell application "iTerm2" to get contents of current session of current window'
    rc, out, e = run_cmd([exe, "-e", script])
    return {"backend": "iterm2", "ok": rc == 0, "stdout": out, "stderr": e}


def send_command(backend: str | None, action: str, target: str, text: str) -> dict:
    if not text.strip():
        return {"ok": False, "error": "Empty text/prompt."}
    if not is_safe_text(text):
        return {"ok": False, "error": "Blocked by safety filter."}
    name, exe, err = pick_backend(backend)
    if not name or not exe:
        return {"ok": False, "error": err}

    if name == "orca":
        if action == "launch":
            args = [exe, "agent", "launch", "--agent", "claude", "--prompt", text, "--json"]
        else:
            args = [exe, "terminal", "send"]
            if target:
                args += ["--terminal", target]
            args += ["--text", text, "--enter", "--json"]
        rc, out, e = run_cmd(args)
        return {"backend": "orca", "ok": rc == 0, "stdout": out, "stderr": e}

    if name == "herdr":
        session_name = target or "claude-task"
        if action == "launch":
            quoted = text.replace("'", "'\\''")
            args = [exe, "run", "--bg", "--name", session_name, f"claude -p '{quoted}'"]
        else:
            args = [exe, "run", "--bg", "--name", session_name, text]
        rc, out, e = run_cmd(args)
        return {"backend": "herdr", "ok": rc == 0, "stdout": out, "stderr": e}

    command = f"claude -p {shlex.quote(text)}" if action == "launch" else text
    script = (
        'tell application "iTerm2" to tell current session of current window '
        f"to write text {applescript_string(command)}"
    )
    rc, out, e = run_cmd([exe, "-e", script])
    return {"backend": "iterm2", "ok": rc == 0, "stdout": out, "stderr": e}


class Handler(BaseHTTPRequestHandler):
    server_version = f"agent-bridge/{__version__}"

    def _send_json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self) -> bool:
        if not TOKEN:
            return False
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        supplied = header[7:].strip()
        return hmac.compare_digest(supplied, TOKEN)

    def _path(self) -> str:
        return urlsplit(self.path).path

    def _read_json_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            return None
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else "{}"
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def do_GET(self) -> None:
        path = self._path()
        if path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "agent-bridge",
                    "version": __version__,
                    "backends": {k: bool(v) for k, v in detect_backends().items()},
                },
            )
            return
        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "Unauthorized"})
            return
        if path == "/sessions":
            self._send_json(200, list_sessions())
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "Unauthorized"})
            return
        path = self._path()
        if path not in ("/read", "/send"):
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        body = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": "Invalid JSON body."})
            return
        if path == "/read":
            res = read_session(body.get("backend"), str(body.get("target", "")))
            self._send_json(200 if res.get("ok") else 400, res)
            return
        res = send_command(
            body.get("backend"),
            str(body.get("action", "launch")),
            str(body.get("target", "")),
            str(body.get("text", "")),
        )
        self._send_json(200 if res.get("ok") else 400, res)

    def log_message(self, fmt: str, *args) -> None:
        print(f"[bridge] {self.address_string()} - {fmt % args}", flush=True)


def main() -> int:
    argv = sys.argv[1:]
    if "--version" in argv or "-V" in argv:
        print(f"agent-bridge {__version__}")
        return 0
    if "--help" in argv or "-h" in argv:
        print(__doc__.strip())
        return 0

    if not TOKEN:
        print(
            "ERROR: No bridge token found. Set BRIDGE_TOKEN or run install.sh "
            f"(expected token file: {DEFAULT_TOKEN_FILE}).",
            file=sys.stderr,
        )
        return 1

    server = ThreadingHTTPServer((HOST, PORT), Handler)

    def _shutdown(signum, _frame):
        print(f"[bridge] signal {signum} received, shutting down", flush=True)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(f"[bridge] agent-bridge {__version__} listening on http://{HOST}:{PORT}", flush=True)
    print(f"[bridge] detected backends: {detect_backends()}", flush=True)
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
