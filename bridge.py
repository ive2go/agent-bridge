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
  POST /events    -> store one agent-turn event (normalized fields, or raw Claude Code hook JSON:
                     hook_event_name, session_id, cwd, last_assistant_message / message, stop_hook_active)
  GET  /events    -> ?since=<seq>&limit=<n> -> {"ok": true, "latest_seq": N, "events": [...]} (oldest first)

Claude Code hook helpers:
  python3 bridge.py --install-claude-hook     # merge Stop + Notification hooks into ~/.claude/settings.json
  python3 bridge.py --uninstall-claude-hook   # remove only the agent-bridge hook entries
  python3 bridge.py --emit-event <name>       # read hook JSON on stdin and POST /events (never fails)

Usage:
  BRIDGE_TOKEN=$(openssl rand -hex 24) python3 bridge.py
  # or, after running install.sh:
  agent-bridge status
  agent-bridge hook install
  agent-bridge events
"""
from __future__ import annotations

import hmac
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

__version__ = "0.2.0"

HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("BRIDGE_PORT", "8765"))
TIMEOUT_S = int(os.environ.get("BRIDGE_TIMEOUT", "20"))
MAX_BODY_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_TOKEN_FILE = os.path.join(os.path.expanduser("~"), ".config", "agent-bridge", "token")

# --- Event store (v0.2.0) ---------------------------------------------------
# Persistent bounded JSONL store for agent-turn events (Stop / Notification / ...).
DEFAULT_EVENTS_FILE = os.path.join(
    os.path.expanduser("~"), ".local", "share", "agent-bridge", "events.jsonl"
)
MAX_EVENTS = 200  # keep only the newest N events on every write
SUMMARY_MAX_CHARS = 500
EVENTS_DEFAULT_LIMIT = 20
EVENTS_MAX_LIMIT = 100
EVENTS_LOCK = threading.Lock()

# Claude Code hook events that --install-claude-hook wires up: (settings key, emit-event name)
CLAUDE_HOOK_EVENTS = (("Stop", "stop"), ("Notification", "notification"))
CLAUDE_HOOK_TIMEOUT_S = 5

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


# --- Event store helpers ----------------------------------------------------

def events_file_path() -> str:
    """Path of the JSONL event store (override with AGENT_BRIDGE_EVENTS for tests)."""
    override = os.environ.get("AGENT_BRIDGE_EVENTS", "").strip()
    if override:
        return os.path.expanduser(override)
    return DEFAULT_EVENTS_FILE


def _now_iso_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def normalize_event_name(name) -> str:
    """Normalize 'Stop', 'SubagentStop', 'pre-tool-use', 'CUSTOM' -> snake_case lowercase."""
    text = str(name or "").strip()
    if not text:
        return ""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    text = re.sub(r"[^A-Za-z0-9]+", "_", text)
    return text.strip("_").lower()


def normalize_summary(value, limit: int = SUMMARY_MAX_CHARS) -> str:
    """Collapse whitespace and truncate cleanly to `limit` characters (ellipsis included)."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False)
        except Exception:
            text = str(value)
    else:
        text = str(value)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def normalize_event_payload(body: dict) -> dict:
    """Accept normalized fields or raw Claude Code hook stdin JSON and normalize them."""
    raw_event = body.get("event") or body.get("hook_event_name") or ""
    event_name = normalize_event_name(raw_event) or "custom"
    agent = str(body.get("agent") or "claude-code").strip() or "claude-code"
    cwd = str(body.get("cwd") or "").strip()
    session_id = str(body.get("session_id") or "").strip()
    summary_src = None
    for key in ("summary", "last_assistant_message", "message"):
        val = body.get(key)
        if val not in (None, ""):
            summary_src = val
            break
    out: dict = {
        "agent": agent,
        "event": event_name,
        "cwd": cwd,
        "session_id": session_id,
        "summary": normalize_summary(summary_src),
    }
    if "stop_hook_active" in body and body["stop_hook_active"] is not None:
        out["stop_hook_active"] = parse_bool(body.get("stop_hook_active"), default=False)
    return out


def _event_seq(event) -> int:
    try:
        return int(event.get("seq", 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def load_events(path: str | None = None) -> list[dict]:
    """Read stored events (oldest-to-newest by seq). Missing or corrupt lines are ignored."""
    path = path or events_file_path()
    events: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    events.append(obj)
    except OSError:
        return []
    events.sort(key=_event_seq)
    return events


def _write_events(path: str, events: list[dict]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            for event in events:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def append_event(event: dict, path: str | None = None) -> dict:
    """Assign the next monotonic seq + UTC timestamp, persist, and trim to MAX_EVENTS."""
    path = path or events_file_path()
    with EVENTS_LOCK:
        events = load_events(path)
        last_seq = max((_event_seq(e) for e in events), default=0)
        stored: dict = {
            "seq": last_seq + 1,
            "ts": _now_iso_utc(),
            "agent": str(event.get("agent") or "claude-code"),
            "event": str(event.get("event") or "custom"),
            "cwd": str(event.get("cwd") or ""),
            "session_id": str(event.get("session_id") or ""),
            "summary": str(event.get("summary") or ""),
        }
        if "stop_hook_active" in event and event["stop_hook_active"] is not None:
            stored["stop_hook_active"] = bool(event["stop_hook_active"])
        events.append(stored)
        events.sort(key=_event_seq)
        if len(events) > MAX_EVENTS:
            events = events[-MAX_EVENTS:]
        _write_events(path, events)
        return stored


def get_events(since: int = 0, limit: int = EVENTS_DEFAULT_LIMIT) -> dict:
    """Return events with seq > since, oldest-to-newest (cursor-friendly), plus latest_seq."""
    events = load_events()
    latest_seq = _event_seq(events[-1]) if events else 0
    newer = [ev for ev in events if _event_seq(ev) > since]
    return {"ok": True, "latest_seq": latest_seq, "events": newer[:limit]}


# --- Hook sender CLI (--emit-event) -----------------------------------------

def _read_stdin_json(timeout_s: float = 0.75) -> dict:
    """Best-effort read of a JSON object from stdin. Never blocks for long, never raises."""
    try:
        stdin = sys.stdin
        if stdin is None or stdin.isatty():
            return {}
    except Exception:
        return {}
    chunks: list[bytes] = []
    try:
        fd = stdin.fileno()
    except Exception:
        fd = None
    if fd is not None and hasattr(select, "select"):
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                ready, _, _ = select.select([fd], [], [], remaining)
                if not ready:
                    break
                data = os.read(fd, 65536)
                if not data:
                    break
                chunks.append(data)
        except Exception:
            pass
    else:
        try:
            text = stdin.read()
            if isinstance(text, str):
                text = text.encode("utf-8", errors="replace")
            chunks.append(text)
        except Exception:
            pass
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {"message": raw}
    return data if isinstance(data, dict) else {"message": raw}


def emit_event_cli(event_name: str) -> int:
    """Read hook JSON from stdin and POST it to the local bridge.

    Never fails loudly and always returns 0 so a stopped daemon or bad payload
    can never break Claude Code.
    """
    try:
        payload = _read_stdin_json()
        if event_name:
            payload["event"] = event_name
        elif not payload.get("event") and not payload.get("hook_event_name"):
            payload["event"] = "custom"
        token = load_token()
        if not token:
            return 0
        port = (
            os.environ.get("AGENT_BRIDGE_PORT", "").strip()
            or os.environ.get("BRIDGE_PORT", "").strip()
            or "8765"
        )
        url = f"http://127.0.0.1:{port}/events"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(req, timeout=2) as resp:
            resp.read()
    except Exception:
        pass
    return 0


# --- Claude Code hook install / uninstall -----------------------------------

def claude_settings_path() -> str:
    """~/.claude/settings.json (override: AGENT_BRIDGE_CLAUDE_SETTINGS or CLAUDE_CONFIG_DIR)."""
    override = os.environ.get("AGENT_BRIDGE_CLAUDE_SETTINGS", "").strip()
    if override:
        return os.path.expanduser(override)
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if config_dir:
        return os.path.join(os.path.expanduser(config_dir), "settings.json")
    return os.path.join(os.path.expanduser("~"), ".claude", "settings.json")


def claude_bridge_script_path() -> str:
    """Absolute path of this bridge.py, kept as invoked (symlinked opt paths stay stable)."""
    return os.path.abspath(__file__)


def _hook_command(event_key: str) -> str:
    python = shlex.quote(sys.executable or "python3")
    script = shlex.quote(claude_bridge_script_path())
    return f"{python} {script} --emit-event {event_key}"


def _make_hook_group(event_key: str) -> dict:
    return {
        "matcher": "",
        "hooks": [
            {
                "type": "command",
                "command": _hook_command(event_key),
                "timeout": CLAUDE_HOOK_TIMEOUT_S,
            }
        ],
    }


def _is_agent_bridge_hook(hook) -> bool:
    if not isinstance(hook, dict):
        return False
    command = hook.get("command")
    if not isinstance(command, str):
        return False
    return "--emit-event" in command and ("bridge.py" in command or "agent-bridge" in command)


def _strip_agent_bridge_hooks(groups: list) -> list:
    """Return groups with only agent-bridge hooks removed; user hooks/groups stay intact."""
    kept: list = []
    for group in groups:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            original = group["hooks"]
            remaining = [h for h in original if not _is_agent_bridge_hook(h)]
            if not remaining:
                if not original:  # preserve an (unusual) empty group untouched
                    kept.append(group)
                continue
            if len(remaining) != len(original):
                new_group = dict(group)
                new_group["hooks"] = remaining
                kept.append(new_group)
            else:
                kept.append(group)
        else:
            kept.append(group)
    return kept


def _read_settings_file(path: str) -> tuple[dict, str | None]:
    """Return (parsed settings, original raw text or None if the file does not exist)."""
    if not os.path.exists(path):
        return {}, None
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            raw = fh.read()
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if not raw.strip():
        return {}, raw
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc}); refusing to modify it") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object; refusing to modify it")
    return data, raw


def _write_settings_file(path: str, data: dict, original_raw: str | None) -> str | None:
    """Atomically write settings, backing up the previous file to <path>.bak."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    backup_path = None
    if original_raw is not None:
        backup_path = path + ".bak"
        with open(backup_path, "w", encoding="utf-8") as fh:
            fh.write(original_raw)
        try:
            os.chmod(backup_path, os.stat(path).st_mode & 0o777)
        except OSError:
            pass
    mode = 0o644
    if os.path.exists(path):
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            pass
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".settings.json.", dir=parent)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return backup_path


def update_claude_hooks(install: bool) -> tuple[bool, str, str | None]:
    """Merge (or remove) ONLY agent-bridge entries under hooks.Stop / hooks.Notification.

    Returns (changed, message, backup_path). Raises ValueError on unreadable/invalid
    settings so the user's file is never clobbered.
    """
    path = claude_settings_path()
    data, original_raw = _read_settings_file(path)
    hooks = data.get("hooks")
    if hooks is None:
        if not install:
            return False, f"제거할 agent-bridge Claude Code 훅이 없습니다: {path}", None
        hooks = {}
        data["hooks"] = hooks
    if not isinstance(hooks, dict):
        raise ValueError(f"{path}: 'hooks' must be a JSON object; refusing to modify it")
    changed = False
    for event_name, event_key in CLAUDE_HOOK_EVENTS:
        groups = hooks.get(event_name)
        if groups is None:
            groups = []
        elif not isinstance(groups, list):
            raise ValueError(
                f"{path}: 'hooks.{event_name}' must be a JSON array; refusing to modify it"
            )
        cleaned = _strip_agent_bridge_hooks(groups)
        if install:
            new_groups = cleaned + [_make_hook_group(event_key)]
        else:
            new_groups = cleaned
        if new_groups != groups:
            changed = True
        if new_groups:
            hooks[event_name] = new_groups
        elif event_name in hooks:
            del hooks[event_name]
            changed = True
    if not hooks and "hooks" in data:
        del data["hooks"]
        changed = True
    if not changed:
        if install:
            return False, f"Claude Code 훅이 이미 최신 상태입니다 (변경 없음): {path}", None
        return False, f"제거할 agent-bridge Claude Code 훅이 없습니다: {path}", None
    backup_path = _write_settings_file(path, data, original_raw)
    if install:
        msg = f"✅ Claude Code 훅 등록 완료: {path} (Stop, Notification)"
    else:
        msg = f"✅ Claude Code 훅 제거 완료: {path}"
    if backup_path:
        msg += f" · 백업: {backup_path}"
    return True, msg, backup_path


def install_claude_hook_cli() -> int:
    try:
        _, message, _ = update_claude_hooks(install=True)
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(message, flush=True)
    return 0


def uninstall_claude_hook_cli() -> int:
    try:
        _, message, _ = update_claude_hooks(install=False)
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(message, flush=True)
    return 0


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
                    "endpoints": [
                        "GET /health",
                        "GET /sessions",
                        "POST /read",
                        "POST /send",
                        "POST /key",
                        "POST /events",
                        "GET /events",
                    ],
                },
            )
            return
        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "Unauthorized"})
            return
        if path == "/sessions":
            self._send_json(200, list_sessions())
            return
        if path == "/events":
            qs = parse_qs(urlsplit(self.path).query)
            try:
                since = int((qs.get("since", ["0"])[0] or "0").strip())
                limit = int((qs.get("limit", [str(EVENTS_DEFAULT_LIMIT)])[0] or str(EVENTS_DEFAULT_LIMIT)).strip())
            except (TypeError, ValueError):
                self._send_json(
                    400, {"ok": False, "error": "Invalid 'since' or 'limit' query parameter (integers required)."}
                )
                return
            if since < 0:
                since = 0
            if limit < 1:
                limit = 1
            if limit > EVENTS_MAX_LIMIT:
                limit = EVENTS_MAX_LIMIT
            self._send_json(200, get_events(since=since, limit=limit))
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "Unauthorized"})
            return
        path = self._path()
        if path not in ("/read", "/send", "/key", "/events"):
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        body = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": "Invalid JSON body."})
            return
        if path == "/events":
            try:
                stored = append_event(normalize_event_payload(body))
            except OSError as exc:
                self._send_json(500, {"ok": False, "error": f"Failed to store event: {exc}"})
                return
            self._send_json(200, {"ok": True, "event": stored})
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

    emit_event = None
    install_hook = False
    uninstall_hook = False
    for i, arg in enumerate(argv):
        if arg == "--emit-event":
            emit_event = argv[i + 1] if i + 1 < len(argv) else ""
        elif arg.startswith("--emit-event="):
            emit_event = arg.split("=", 1)[1]
        elif arg == "--install-claude-hook":
            install_hook = True
        elif arg == "--uninstall-claude-hook":
            uninstall_hook = True
    if emit_event is not None:
        return emit_event_cli(emit_event)
    if uninstall_hook:
        return uninstall_claude_hook_cli()
    if install_hook:
        return install_claude_hook_cli()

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
