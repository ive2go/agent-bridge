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
  GET  /health    -> {"ok": true, "service": "agent-bridge", "version": "...", "backends": {...}, "endpoints": [...]}
  GET  /sessions  -> lists terminal sessions for the active/preferred backend
  POST /read      -> {"backend": "orca|herdr|iterm2", "target": "..."}
  POST /send      -> {"backend": "...", "action": "launch|send", "target": "...", "text": "...", "submit": true}
  POST /key       -> {"backend": "orca|herdr|iterm2", "target": "...", "key": "enter"}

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
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

__version__ = "0.1.1"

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

# Allowlist of key names -> raw bytes written to the terminal PTY.
# Names are matched case-insensitively (see resolve_key).
KEY_SEQUENCES: dict[str, bytes] = {
    "enter": b"\r",
    "return": b"\r",
    "esc": b"\x1b",
    "escape": b"\x1b",
    "ctrl-c": b"\x03",
    "ctrl+c": b"\x03",
    "tab": b"\t",
    "ctrl-u": b"\x15",
    "ctrl+u": b"\x15",
    "backspace": b"\x7f",
    "space": b" ",
    "up": b"\x1b[A",
    "down": b"\x1b[B",
    "left": b"\x1b[D",
    "right": b"\x1b[C",
}
KEY_NAMES = tuple(KEY_SEQUENCES)

# Key names accepted by `hc keys <terminal> <key...>` (herdr-core).
HERDR_KEYS: dict[str, str] = {
    "enter": "enter",
    "return": "enter",
    "esc": "esc",
    "escape": "esc",
    "ctrl-c": "ctrl+c",
    "ctrl+c": "ctrl+c",
    "tab": "tab",
    "ctrl-u": "ctrl+u",
    "ctrl+u": "ctrl+u",
    "backspace": "backspace",
    "space": "space",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
}

# Brief pause between typing text and writing the submit CR to iTerm2.
SUBMIT_DELAY_S = 0.15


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


def applescript_bytes_expr(seq: bytes) -> str:
    """
    Build an AppleScript expression that yields exactly these ASCII bytes as text.
    Printable ASCII stays literal; control bytes become ASCII character N.
    The CR byte becomes (ASCII character 13) and ESC [ A becomes
    ((ASCII character 27) & "[A").
    """
    parts: list[str] = []
    literal = ""
    for byte in seq:
        if 0x20 <= byte <= 0x7E and byte not in (0x22, 0x5C):  # printable, not double-quote or backslash
            literal += chr(byte)
            continue
        if literal:
            parts.append(applescript_string(literal))
            literal = ""
        parts.append(f"(ASCII character {byte})")
    if literal:
        parts.append(applescript_string(literal))
    if not parts:
        return '""'
    if len(parts) == 1:
        return parts[0]
    return "(" + " & ".join(parts) + ")"


def iterm2_write_script(text_expr: str, newline: bool = False) -> str:
    """AppleScript writing raw text to the current iTerm2 session PTY (no Accessibility permission)."""
    return (
        'tell application "iTerm2" to tell current session of current window '
        f"to write text {text_expr} newline {'YES' if newline else 'NO'}"
    )


def resolve_key(key: str) -> tuple[str, bytes] | None:
    """Return (normalized_name, bytes) for an allowlisted key, else None."""
    name = key.strip().lower()
    seq = KEY_SEQUENCES.get(name)
    if seq is None:
        return None
    return name, seq


def parse_bool(value, default: bool = True) -> bool:
    """Coerce a JSON value to bool; missing/unknown values fall back to default."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "y", "on"):
            return True
        if lowered in ("0", "false", "no", "n", "off"):
            return False
    return default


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


def send_command(backend: str | None, action: str, target: str, text: str, submit: bool = True) -> dict:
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
            args += ["--text", text]
            if submit:
                args += ["--enter"]
            args += ["--json"]
        rc, out, e = run_cmd(args)
        return {"backend": "orca", "ok": rc == 0, "stdout": out, "stderr": e}

    if name == "herdr":
        session_name = target or "claude-task"
        if action == "launch":
            quoted = text.replace("'", "'\\''")
            args = [exe, "run", "--bg", "--name", session_name, f"claude -p '{quoted}'"]
        else:
            if not submit:
                return {
                    "ok": False,
                    "error": "submit=false is not supported on the herdr backend: `hc send` always presses Enter. Use submit=true, or the iterm2/orca backend for drafts.",
                }
            # `hc send <terminal> <text>` pastes the text and presses Enter atomically.
            args = [exe, "send", session_name, text]
        rc, out, e = run_cmd(args)
        return {"backend": "herdr", "ok": rc == 0, "stdout": out, "stderr": e}

    # iterm2: type the text with no trailing newline (TUI-safe with bracketed paste),
    # pause briefly, then write a raw CR byte so Claude Code / Codex / agy submit the prompt.
    command = f"claude -p {shlex.quote(text)}" if action == "launch" else text
    script = iterm2_write_script(applescript_string(command), newline=False)
    rc, out, e = run_cmd([exe, "-e", script])
    if rc != 0:
        return {"backend": "iterm2", "ok": False, "stdout": out, "stderr": e, "submitted": False}
    if not submit:
        return {"backend": "iterm2", "ok": True, "stdout": out, "stderr": e, "submitted": False}
    time.sleep(SUBMIT_DELAY_S)
    submit_script = iterm2_write_script(applescript_bytes_expr(b"\r"), newline=False)
    rc2, out2, e2 = run_cmd([exe, "-e", submit_script])
    stdout = "\n".join(part for part in (out, out2) if part)
    stderr = "\n".join(part for part in (e, e2) if part)
    return {"backend": "iterm2", "ok": rc2 == 0, "stdout": stdout, "stderr": stderr, "submitted": rc2 == 0}


def send_key(backend: str | None, target: str, key: str) -> dict:
    """Press one allowlisted key on the selected terminal backend."""
    resolved = resolve_key(key)
    if resolved is None:
        return {
            "ok": False,
            "error": f"Unknown key '{key}'. Allowed keys: {', '.join(KEY_NAMES)}.",
            "allowed_keys": list(KEY_NAMES),
        }
    key_name, seq = resolved
    name, exe, err = pick_backend(backend)
    if not name or not exe:
        return {"ok": False, "error": err}

    if name == "iterm2":
        # Write the raw control/escape bytes straight to the session PTY via AppleScript.
        script = iterm2_write_script(applescript_bytes_expr(seq), newline=False)
        rc, out, e = run_cmd([exe, "-e", script])
        return {"backend": "iterm2", "ok": rc == 0, "key": key_name, "stdout": out, "stderr": e}

    if name == "herdr":
        # `hc keys <terminal> <key...>` presses named keys without pressing Enter.
        args = [exe, "keys", target or "claude-task", HERDR_KEYS[key_name]]
        rc, out, e = run_cmd(args)
        return {"backend": "herdr", "ok": rc == 0, "key": key_name, "stdout": out, "stderr": e}

    # orca: without --enter, `terminal send --text` writes control bytes to the PTY verbatim.
    args = [exe, "terminal", "send"]
    if target:
        args += ["--terminal", target]
    args += ["--text", seq.decode("ascii"), "--json"]
    rc, out, e = run_cmd(args)
    return {"backend": "orca", "ok": rc == 0, "key": key_name, "stdout": out, "stderr": e}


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
                    "endpoints": ["GET /health", "GET /sessions", "POST /read", "POST /send", "POST /key"],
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
        if path not in ("/read", "/send", "/key"):
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        body = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": "Invalid JSON body."})
            return
        if path == "/read":
            res = read_session(body.get("backend"), str(body.get("target", "") or ""))
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/key":
            res = send_key(
                body.get("backend"),
                str(body.get("target", "") or ""),
                str(body.get("key", "") or ""),
            )
            self._send_json(200 if res.get("ok") else 400, res)
            return
        res = send_command(
            body.get("backend"),
            str(body.get("action", "launch")),
            str(body.get("target", "") or ""),
            str(body.get("text", "") or ""),
            submit=parse_bool(body.get("submit"), default=True),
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
