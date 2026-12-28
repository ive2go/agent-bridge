#!/usr/bin/env python3
"""Tests for examples/watcher/check.sh (stdlib only).

Run with:  python3 -m unittest discover -s tests -v
"""
import hashlib
import json
import os
import pathlib
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
WATCHER = REPO_ROOT / "examples" / "watcher" / "check.sh"
TOKEN = "test-token"

DONE_A = "✻ Cooked for 1m 23s · done"
DONE_B = "✽ Worked for 2m 05s · done"
DONE_C = "✳ Baked for 41s · done"


def fingerprint(line):
    return hashlib.sha256(line.encode("utf-8")).hexdigest()[:16]


def make_handler(bridge_state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, status, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self):
            return self.headers.get("Authorization") == f"Bearer {bridge_state['token']}"

        def do_GET(self):
            parsed = urlsplit(self.path)
            qs = parse_qs(parsed.query)
            bridge_state["requests"].append(
                {
                    "method": "GET",
                    "path": parsed.path,
                    "query": qs,
                    "auth": self.headers.get("Authorization"),
                }
            )
            if not self._authorized():
                return self._send_json(401, {"ok": False, "error": "Unauthorized"})
            if parsed.path == "/events":
                since = int(qs.get("since", ["0"])[0])
                limit = int(qs.get("limit", ["20"])[0])
                events = [e for e in bridge_state["events"] if e["seq"] > since][:limit]
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "latest_seq": bridge_state["latest_seq"],
                        "events": events,
                    },
                )
            return self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                return self._send_json(400, {"ok": False, "error": "Invalid JSON body."})
            path = urlsplit(self.path).path
            bridge_state["requests"].append(
                {
                    "method": "POST",
                    "path": path,
                    "body": body,
                    "auth": self.headers.get("Authorization"),
                }
            )
            if not self._authorized():
                return self._send_json(401, {"ok": False, "error": "Unauthorized"})
            if path == "/read":
                if not bridge_state["read_ok"]:
                    return self._send_json(400, {"ok": False, "error": "read failed"})
                return self._send_json(
                    200,
                    {
                        "backend": body.get("backend"),
                        "ok": True,
                        "stdout": bridge_state["screen"],
                        "stderr": "",
                    },
                )
            return self._send_json(404, {"ok": False, "error": "Not found"})

    return Handler


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = pathlib.Path(self.tmp.name) / "state" / "cursor.json"

        self.mock = {
            "token": TOKEN,
            "events": [],
            "latest_seq": 0,
            "screen": "",
            "read_ok": True,
            "requests": [],
        }
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.mock))
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True
        )
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _stop_server(self):
        if getattr(self, "_stopped", False):
            return
        self._stopped = True
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def run_watcher(self, overrides=None):
        env = os.environ.copy()
        for key in (
            "AGENT_BRIDGE_URL",
            "AGENT_BRIDGE_TOKEN",
            "AGENT_BRIDGE_BACKEND",
            "AGENT_BRIDGE_TARGET",
            "WATCHER_STATE",
        ):
            env.pop(key, None)
        env["AGENT_BRIDGE_URL"] = self.base_url
        env["AGENT_BRIDGE_TOKEN"] = TOKEN
        env["WATCHER_STATE"] = str(self.state_path)
        for key, value in (overrides or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return subprocess.run(
            ["/bin/sh", str(WATCHER)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def write_state(self, value):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def clear_pending(self):
        state = self.state()
        state.pop("pending", None)
        self.write_state(state)

    def add_event(self, event, summary="turn finished"):
        self.mock["latest_seq"] += 1
        ev = {
            "seq": self.mock["latest_seq"],
            "ts": "2026-01-01T00:00:00.000Z",
            "agent": "claude-code",
            "event": event,
            "cwd": "/tmp/project",
            "session_id": "abc",
            "summary": summary,
        }
        self.mock["events"].append(ev)
        return ev

    # --- Layer 1 -----------------------------------------------------------

    def test_hook_event_fires_and_syncs_screen_done(self):
        self.mock["screen"] = f"hello\n{DONE_A}\n"
        first = self.run_watcher()
        self.assertEqual(first.returncode, 1, first.stderr)
        self.assertEqual(self.state()["last_screen_done"], fingerprint(DONE_A))

        stop = self.add_event("stop", "작업 완료")
        self.mock["screen"] = f"prompt\n{DONE_B}\n"
        fired = self.run_watcher()

        self.assertEqual(fired.returncode, 0, fired.stderr)
        payload = json.loads(fired.stdout)
        self.assertEqual(payload["reason"], "hook_event")
        self.assertEqual(payload["events"], [stop])
        self.assertEqual(payload["screen_done_line"], DONE_B)
        state = self.state()
        self.assertEqual(state["last_seq"], 1)
        self.assertEqual(state["last_screen_done"], fingerprint(DONE_B))
        self.assertEqual(state["pending"]["reason"], "hook_event")

        # Pending is preserved (reported again) until the consumer clears it.
        requests_before = len(self.mock["requests"])
        again = self.run_watcher()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout)["reason"], "hook_event")
        self.assertEqual(len(self.mock["requests"]), requests_before)

        # After clearing pending, the already-synced screen line stays quiet.
        self.clear_pending()
        quiet = self.run_watcher()
        self.assertEqual(quiet.returncode, 1, quiet.stderr)
        self.assertEqual(quiet.stdout.strip(), "")
        self.assertNotIn("pending", self.state())
        self.assertEqual(self.state()["last_screen_done"], fingerprint(DONE_B))

    def test_hook_event_types_and_backend_target_are_forwarded(self):
        self.mock["screen"] = DONE_A
        self.run_watcher(overrides={"AGENT_BRIDGE_BACKEND": "orca", "AGENT_BRIDGE_TARGET": "worktree-1"})
        read_requests = [r for r in self.mock["requests"] if r["method"] == "POST" and r["path"] == "/read"]
        self.assertEqual(len(read_requests), 1)
        self.assertEqual(read_requests[0]["body"], {"backend": "orca", "target": "worktree-1"})

        for event_name in ("notification", "subagent_stop", "custom"):
            self.add_event(event_name)
            fired = self.run_watcher()
            self.assertEqual(fired.returncode, 0, fired.stderr)
            self.assertEqual(json.loads(fired.stdout)["reason"], "hook_event")
            self.clear_pending()

    def test_unrelated_event_advances_cursor_quietly(self):
        self.mock["screen"] = DONE_A
        self.assertEqual(self.run_watcher().returncode, 1)
        self.add_event("heartbeat")

        quiet = self.run_watcher()
        self.assertEqual(quiet.returncode, 1, quiet.stderr)
        self.assertEqual(quiet.stdout.strip(), "")
        self.assertEqual(self.state()["last_seq"], 1)
        self.assertNotIn("pending", self.state())

        stop = self.add_event("stop")
        fired = self.run_watcher()
        self.assertEqual(fired.returncode, 0, fired.stderr)
        payload = json.loads(fired.stdout)
        self.assertEqual(payload["events"], [stop])
        self.assertEqual(payload["since"], 1)

    def test_hook_event_still_fires_when_screen_read_fails(self):
        self.assertEqual(self.run_watcher().returncode, 1)
        self.add_event("stop")
        self.mock["read_ok"] = False

        fired = self.run_watcher()
        self.assertEqual(fired.returncode, 0, fired.stderr)
        payload = json.loads(fired.stdout)
        self.assertEqual(payload["reason"], "hook_event")
        self.assertIsNone(payload["screen_done_line"])

    # --- Layer 2 -----------------------------------------------------------

    def test_first_screen_only_run_initializes_baseline_quietly(self):
        self.mock["screen"] = f"old output\n{DONE_A}\nprompt\n"
        first = self.run_watcher()
        self.assertEqual(first.returncode, 1, first.stderr)
        self.assertEqual(first.stdout.strip(), "")
        state = self.state()
        self.assertEqual(state["last_seq"], 0)
        self.assertEqual(state["last_screen_done"], fingerprint(DONE_A))
        self.assertNotIn("pending", state)

    def test_screen_fallback_fires_when_done_line_changes(self):
        self.mock["screen"] = DONE_A
        self.assertEqual(self.run_watcher().returncode, 1)

        self.mock["screen"] = f"{DONE_A}\nnew output\n{DONE_B}\n"
        fired = self.run_watcher()
        self.assertEqual(fired.returncode, 0, fired.stderr)
        payload = json.loads(fired.stdout)
        self.assertEqual(payload["reason"], "screen_fallback")
        self.assertEqual(payload["screen_done_line"], DONE_B)
        self.assertEqual(payload["screen_done_fp"], fingerprint(DONE_B))
        state = self.state()
        self.assertEqual(state["pending"]["reason"], "screen_fallback")
        self.assertEqual(state["last_screen_done"], fingerprint(DONE_B))

        self.clear_pending()
        self.assertEqual(self.run_watcher().returncode, 1)

        self.mock["screen"] = f"{DONE_B}\n{DONE_C}\n"
        third = self.run_watcher()
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertEqual(json.loads(third.stdout)["screen_done_line"], DONE_C)

    def test_duplicate_unchanged_screen_line_stays_quiet(self):
        self.mock["screen"] = DONE_A
        self.assertEqual(self.run_watcher().returncode, 1)
        for _ in range(2):
            quiet = self.run_watcher()
            self.assertEqual(quiet.returncode, 1, quiet.stderr)
            self.assertEqual(quiet.stdout.strip(), "")
        state = self.state()
        self.assertEqual(state["last_screen_done"], fingerprint(DONE_A))
        self.assertNotIn("pending", state)

    def test_done_line_outside_last_60_lines_is_ignored(self):
        self.mock["screen"] = "\n".join([DONE_A] + ["filler line"] * 60)
        first = self.run_watcher()
        self.assertEqual(first.returncode, 1, first.stderr)
        self.assertNotIn("last_screen_done", self.state())

        # 59 lines after the completion line keeps it inside the 60-line tail.
        self.mock["screen"] = "\n".join([DONE_B] + ["filler line"] * 59)
        self.assertEqual(self.run_watcher().returncode, 1)
        self.assertEqual(self.state()["last_screen_done"], fingerprint(DONE_B))

    # --- Errors ------------------------------------------------------------

    def test_missing_env_exits_2(self):
        no_token = self.run_watcher(overrides={"AGENT_BRIDGE_TOKEN": None})
        self.assertEqual(no_token.returncode, 2)
        self.assertIn("AGENT_BRIDGE_TOKEN", no_token.stderr)
        self.assertFalse(self.state_path.exists())

        no_url = self.run_watcher(overrides={"AGENT_BRIDGE_URL": None})
        self.assertEqual(no_url.returncode, 2)
        self.assertIn("AGENT_BRIDGE_URL", no_url.stderr)

        empty_token = self.run_watcher(overrides={"AGENT_BRIDGE_TOKEN": ""})
        self.assertEqual(empty_token.returncode, 2)

    def test_unauthorized_and_unreachable_exit_2(self):
        unauthorized = self.run_watcher(overrides={"AGENT_BRIDGE_TOKEN": "wrong-token"})
        self.assertEqual(unauthorized.returncode, 2)
        self.assertTrue(unauthorized.stderr.strip())

        # Stop the mock server so the connection is refused.
        self._stop_server()
        unreachable = self.run_watcher()
        self.assertEqual(unreachable.returncode, 2)
        self.assertTrue(unreachable.stderr.strip())

    def test_read_failure_exits_2(self):
        self.mock["screen"] = DONE_A
        self.assertEqual(self.run_watcher().returncode, 1)
        self.mock["read_ok"] = False
        failed = self.run_watcher()
        self.assertEqual(failed.returncode, 2)
        self.assertIn("watcher check failed", failed.stderr)


if __name__ == "__main__":
    unittest.main()
