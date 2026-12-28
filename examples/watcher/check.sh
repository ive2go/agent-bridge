#!/bin/sh
# agent-bridge 2-layer completion watcher (example)
#
# Polls an agent-bridge daemon for Claude Code turn completion without curl/jq:
#   Layer 1 (primary):  GET  /events  -> stop / notification / subagent_stop / custom hook events
#   Layer 2 (failsafe): POST /read    -> Claude Code "… for … · done" line in the last 60 lines
#
# Required env:
#   AGENT_BRIDGE_URL    e.g. https://<your-host>.ts.net  or  http://127.0.0.1:8765
#   AGENT_BRIDGE_TOKEN  Bearer token  (agent-bridge token)
# Optional env:
#   AGENT_BRIDGE_BACKEND  default: iterm2   (iterm2 | orca | herdr)
#   AGENT_BRIDGE_TARGET   default: ""       (session target; unused by the iterm2 backend)
#   WATCHER_STATE         default: <this script dir>/state/cursor.json
#
# Exit codes: 0 = new event/completion detected (JSON on stdout), 1 = quiet, 2 = observation error.
# See README.md in this directory.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
export WATCHER_STATE="${WATCHER_STATE:-$SCRIPT_DIR/state/cursor.json}"

exec python3 - <<'PY'
import hashlib
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_URL = os.environ.get("AGENT_BRIDGE_URL", "").strip().rstrip("/")
TOKEN = os.environ.get("AGENT_BRIDGE_TOKEN", "").strip()
BACKEND = os.environ.get("AGENT_BRIDGE_BACKEND", "iterm2").strip() or "iterm2"
TARGET = os.environ.get("AGENT_BRIDGE_TARGET", "")
STATE = Path(os.environ.get("WATCHER_STATE", "state/cursor.json"))

TIMEOUT_S = 15
EVENTS_LIMIT = 20
SCREEN_TAIL_LINES = 60
EVENT_TYPES = ("stop", "notification", "subagent_stop", "custom")

# Claude Code completion line, e.g. "✻ Cooked for 1m 23s · done".
DONE_RE = re.compile(
    r"([✻✽✶✳·*]\s*[^\s·]+\s+for\s+[^\n]*?·\s*done[^\n]*)",
    re.IGNORECASE,
)


def fail(message):
    print(message, file=sys.stderr)
    sys.exit(2)


def save_state(value):
    """Write the cursor state atomically (temp file + rename)."""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_name(STATE.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE)


def request_json(path, payload=None, max_bytes=262144):
    """GET (payload=None) or POST JSON to the bridge and decode the JSON response."""
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "User-Agent": "agent-bridge-watcher-example/1.0",
    }
    data = None
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        method = "POST"
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        raw = resp.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("response too large")
    obj = json.loads(raw.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError(f"unexpected JSON response from {path}")
    return obj


def get_events(since):
    data = request_json(f"/events?since={since}&limit={EVENTS_LIMIT}")
    if data.get("ok") is not True:
        raise ValueError(f"unexpected /events response: {data!r}")
    latest_seq = data.get("latest_seq", since)
    events = data.get("events", [])
    if type(latest_seq) is not int or not isinstance(events, list):
        raise ValueError(f"unexpected /events response shape: {data!r}")
    return latest_seq, events


def read_screen_done_marker():
    """Return (fingerprint, line) for the newest completion line on screen, or (None, None)."""
    res = request_json("/read", {"backend": BACKEND, "target": TARGET}, max_bytes=524288)
    if res.get("ok") is not True:
        raise ValueError(f"/read failed: {res!r}")
    out = res.get("stdout", "")
    if not isinstance(out, str):
        raise ValueError("unexpected /read response: stdout is not a string")
    tail = "\n".join(out.splitlines()[-SCREEN_TAIL_LINES:])
    matches = DONE_RE.findall(tail)
    if not matches:
        return None, None
    last_line = matches[-1].strip()
    fingerprint = hashlib.sha256(last_line.encode("utf-8")).hexdigest()[:16]
    return fingerprint, last_line


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def main():
    if not BASE_URL:
        fail("AGENT_BRIDGE_URL is not set (example: https://<your-host>.ts.net)")
    if not (BASE_URL.startswith("http://") or BASE_URL.startswith("https://")):
        fail(f"AGENT_BRIDGE_URL must start with http:// or https://: {BASE_URL!r}")
    if not TOKEN:
        fail("AGENT_BRIDGE_TOKEN is not set (get it with: agent-bridge token)")

    try:
        state = (
            json.loads(STATE.read_text(encoding="utf-8"))
            if STATE.exists()
            else {"last_seq": 0}
        )
        if not isinstance(state, dict) or type(state.get("last_seq", 0)) is not int:
            raise ValueError("invalid cursor state")

        # A pending delivery stays reported until the consumer clears it.
        pending = state.get("pending")
        if pending:
            print(json.dumps(pending, ensure_ascii=False))
            return 0

        since = state.get("last_seq", 0)
        last_screen_done = state.get("last_screen_done")

        # --- Layer 1 (primary): hook events from GET /events ---
        latest_seq, events = get_events(since)
        dict_events = [e for e in events if isinstance(e, dict)]
        interesting = [e for e in dict_events if e.get("event") in EVENT_TYPES]

        # Advance without skipping events that did not fit in this page (limit=EVENTS_LIMIT).
        seqs = [e.get("seq") for e in dict_events if type(e.get("seq")) is int]
        if len(events) >= EVENTS_LIMIT and seqs:
            next_seq = max(since, max(seqs))
        else:
            next_seq = max(since, latest_seq)

        if interesting:
            try:
                fp, done_line = read_screen_done_marker()
            except (OSError, ValueError, TypeError, KeyError):
                # The hook event is primary; a failed screen read must not drop it.
                fp, done_line = None, None
            pending = {
                "reason": "hook_event",
                "source": f"{BASE_URL}/events",
                "observed_at": now_iso(),
                "since": since,
                "latest_seq": latest_seq,
                "events": interesting,
                "screen_done_line": done_line,
            }
            updated = {"last_seq": next_seq, "pending": pending}
            if fp:
                updated["last_screen_done"] = fp
            elif last_screen_done is not None:
                updated["last_screen_done"] = last_screen_done
            save_state(updated)
            print(json.dumps(pending, ensure_ascii=False))
            return 0

        # --- Layer 2 (failsafe): screen completion line from POST /read ---
        fp, done_line = read_screen_done_marker()

        if last_screen_done is None:
            # First observation: record the baseline quietly so an old completion line never fires.
            if fp is not None:
                save_state({"last_seq": next_seq, "last_screen_done": fp})
            else:
                save_state({"last_seq": next_seq})
            return 1

        if fp is not None and fp != last_screen_done:
            pending = {
                "reason": "screen_fallback",
                "source": f"{BASE_URL}/read",
                "observed_at": now_iso(),
                "last_seq": next_seq,
                "screen_done_fp": fp,
                "screen_done_line": done_line,
            }
            save_state({"last_seq": next_seq, "last_screen_done": fp, "pending": pending})
            print(json.dumps(pending, ensure_ascii=False))
            return 0

        save_state({"last_seq": next_seq, "last_screen_done": last_screen_done})
        return 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"watcher check failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
PY
