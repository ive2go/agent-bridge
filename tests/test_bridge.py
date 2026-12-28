#!/usr/bin/env python3
"""Unit tests for agent-bridge (stdlib only).

Run with:  python3 -m unittest discover -s tests -v
"""
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import bridge  # noqa: E402

TOKEN = "test-token"
IT = "/usr/bin/osascript"
PREFIX = 'tell application "iTerm2" to tell current session of current window to write text '
CR_SCRIPT = PREFIX + "(ASCII character 13) newline NO"


class QuietHandler(bridge.Handler):
    def log_message(self, fmt, *args):
        pass


class BridgeHttpTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.sleeps = []
        self.backends = {"orca": None, "herdr": None, "iterm2": IT}

        self._orig_token = bridge.TOKEN
        self._orig_detect = bridge.detect_backends
        self._orig_run = bridge.subprocess.run
        self._orig_sleep = bridge.time.sleep

        # Isolate the event store so tests never touch the real home directory.
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_events_env = os.environ.get("AGENT_BRIDGE_EVENTS")
        self.events_path = os.path.join(self._tmpdir.name, "events.jsonl")
        os.environ["AGENT_BRIDGE_EVENTS"] = self.events_path

        bridge.TOKEN = TOKEN
        bridge.detect_backends = lambda: dict(self.backends)

        def fake_run(args, **kwargs):
            self.calls.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")

        bridge.subprocess.run = fake_run
        bridge.time.sleep = lambda seconds: self.sleeps.append(seconds)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        bridge.TOKEN = self._orig_token
        bridge.detect_backends = self._orig_detect
        bridge.subprocess.run = self._orig_run
        bridge.time.sleep = self._orig_sleep
        if self._orig_events_env is None:
            os.environ.pop("AGENT_BRIDGE_EVENTS", None)
        else:
            os.environ["AGENT_BRIDGE_EVENTS"] = self._orig_events_env
        self._tmpdir.cleanup()

    def post(self, path, payload, token=TOKEN):
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def get_health(self):
        with urllib.request.urlopen(self.base + "/health", timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def get(self, path, token=TOKEN):
        req = urllib.request.Request(self.base + path, method="GET")
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    # --- /health ---------------------------------------------------------

    def test_health_keeps_fields_and_lists_key_endpoint(self):
        code, data = self.get_health()
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["service"], "agent-bridge")
        self.assertEqual(data["version"], "0.2.0")
        self.assertEqual(data["backends"], {"orca": False, "herdr": False, "iterm2": True})
        self.assertIn("POST /key", data["endpoints"])
        self.assertIn("POST /send", data["endpoints"])
        self.assertIn("POST /events", data["endpoints"])
        self.assertIn("GET /events", data["endpoints"])

    # --- /key auth & allowlist ------------------------------------------

    def test_key_requires_bearer_token(self):
        code, data = self.post("/key", {"backend": "iterm2", "key": "enter"}, token=None)
        self.assertEqual(code, 401)
        self.assertFalse(data["ok"])
        code, data = self.post("/key", {"backend": "iterm2", "key": "enter"}, token="wrong-token")
        self.assertEqual(code, 401)
        self.assertEqual(self.calls, [])

    def test_key_rejects_unknown_key_with_400(self):
        for bad in ("rm -rf", "", "ctrl-z", "f13", "enter; ls", "ctrl-"):
            with self.subTest(key=bad):
                code, data = self.post("/key", {"backend": "iterm2", "key": bad})
                self.assertEqual(code, 400)
                self.assertFalse(data["ok"])
                self.assertIn("allowed_keys", data)
        self.assertEqual(self.calls, [])

    def test_key_rejects_unknown_backend_with_400(self):
        code, data = self.post("/key", {"backend": "tmux", "key": "enter"})
        self.assertEqual(code, 400)
        self.assertFalse(data["ok"])
        self.assertEqual(self.calls, [])

    # --- /key sequences --------------------------------------------------

    def test_resolve_key_byte_sequences(self):
        expected = {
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
        for name, seq in expected.items():
            with self.subTest(key=name):
                resolved = bridge.resolve_key(name.upper())
                self.assertIsNotNone(resolved)
                self.assertEqual(resolved[1], seq)
        self.assertIsNone(bridge.resolve_key("nope"))

    def test_key_iterm2_enter_sends_raw_cr_applescript(self):
        code, data = self.post("/key", {"backend": "iterm2", "target": "", "key": "Enter"})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["key"], "enter")
        self.assertEqual(self.calls, [[IT, "-e", CR_SCRIPT]])
        self.assertEqual(self.sleeps, [])

    def test_key_iterm2_all_allowlisted_scripts(self):
        expected = {
            "enter": "(ASCII character 13)",
            "return": "(ASCII character 13)",
            "esc": "(ASCII character 27)",
            "escape": "(ASCII character 27)",
            "ctrl-c": "(ASCII character 3)",
            "ctrl+c": "(ASCII character 3)",
            "tab": "(ASCII character 9)",
            "ctrl-u": "(ASCII character 21)",
            "ctrl+u": "(ASCII character 21)",
            "backspace": "(ASCII character 127)",
            "space": '" "',
            "up": '((ASCII character 27) & "[A")',
            "down": '((ASCII character 27) & "[B")',
            "left": '((ASCII character 27) & "[D")',
            "right": '((ASCII character 27) & "[C")',
        }
        for key, expr in expected.items():
            with self.subTest(key=key):
                self.calls.clear()
                code, data = self.post("/key", {"backend": "iterm2", "key": key})
                self.assertEqual(code, 200, data)
                self.assertEqual(self.calls, [[IT, "-e", PREFIX + expr + " newline NO"]])

    def test_key_herdr_uses_hc_keys(self):
        self.backends = {"orca": None, "herdr": "/opt/homebrew/bin/hc", "iterm2": None}
        code, data = self.post("/key", {"backend": "herdr", "target": "t1", "key": "CTRL-C"})
        self.assertEqual(code, 200, data)
        self.assertEqual(data["key"], "ctrl-c")
        self.assertEqual(self.calls, [["/opt/homebrew/bin/hc", "keys", "t1", "ctrl+c"]])

        self.calls.clear()
        code, data = self.post("/key", {"backend": "herdr", "target": "t7", "key": "escape"})
        self.assertEqual(code, 200, data)
        self.assertEqual(self.calls, [["/opt/homebrew/bin/hc", "keys", "t7", "esc"]])

    def test_key_orca_writes_control_bytes_without_enter(self):
        self.backends = {"orca": "/usr/local/bin/orca", "herdr": None, "iterm2": None}
        code, data = self.post("/key", {"backend": "orca", "target": "term-1", "key": "esc"})
        self.assertEqual(code, 200, data)
        args = self.calls[0]
        self.assertEqual(
            args,
            ["/usr/local/bin/orca", "terminal", "send", "--terminal", "term-1", "--text", "\x1b", "--json"],
        )
        self.assertNotIn("--enter", args)

        self.calls.clear()
        code, data = self.post("/key", {"backend": "orca", "key": "up"})
        self.assertEqual(code, 200, data)
        self.assertEqual(
            self.calls[0],
            ["/usr/local/bin/orca", "terminal", "send", "--text", "\x1b[A", "--json"],
        )

    # --- /send auto-submit ----------------------------------------------

    def test_send_iterm2_default_submits_with_cr_after_pause(self):
        code, data = self.post(
            "/send", {"backend": "iterm2", "action": "send", "target": "", "text": "echo hi"}
        )
        self.assertEqual(code, 200, data)
        self.assertTrue(data["ok"])
        self.assertTrue(data["submitted"])
        self.assertEqual(
            self.calls,
            [
                [IT, "-e", PREFIX + '"echo hi" newline NO'],
                [IT, "-e", CR_SCRIPT],
            ],
        )
        self.assertEqual(self.sleeps, [0.15])

    def test_send_iterm2_submit_false_does_not_send_cr(self):
        code, data = self.post(
            "/send",
            {"backend": "iterm2", "action": "send", "target": "", "text": "echo hi", "submit": False},
        )
        self.assertEqual(code, 200, data)
        self.assertTrue(data["ok"])
        self.assertFalse(data["submitted"])
        self.assertEqual(self.calls, [[IT, "-e", PREFIX + '"echo hi" newline NO']])
        self.assertEqual(self.sleeps, [])

    def test_send_iterm2_explicit_submit_true_matches_default(self):
        code, data = self.post(
            "/send", {"backend": "iterm2", "action": "send", "text": "hello", "submit": True}
        )
        self.assertEqual(code, 200, data)
        self.assertEqual(self.calls[-1], [IT, "-e", CR_SCRIPT])
        self.assertEqual(len(self.calls), 2)

    def test_send_iterm2_launch_writes_command_then_submits(self):
        code, data = self.post("/send", {"backend": "iterm2", "action": "launch", "text": "run tests"})
        self.assertEqual(code, 200, data)
        self.assertEqual(self.calls[0][2], PREFIX + "\"claude -p 'run tests'\" newline NO")
        self.assertEqual(self.calls[1], [IT, "-e", CR_SCRIPT])

    def test_send_iterm2_escapes_quotes_in_text(self):
        text = 'say "hi" \\ ok'
        code, data = self.post("/send", {"backend": "iterm2", "action": "send", "text": text})
        self.assertEqual(code, 200, data)
        self.assertEqual(
            self.calls[0][2],
            PREFIX + '"say \\"hi\\" \\\\ ok" newline NO',
        )

    def test_send_orca_toggles_enter_flag(self):
        self.backends = {"orca": "/usr/local/bin/orca", "herdr": None, "iterm2": None}
        code, data = self.post(
            "/send", {"backend": "orca", "action": "send", "target": "t1", "text": "npm test"}
        )
        self.assertEqual(code, 200, data)
        self.assertEqual(
            self.calls,
            [
                [
                    "/usr/local/bin/orca",
                    "terminal",
                    "send",
                    "--terminal",
                    "t1",
                    "--text",
                    "npm test",
                    "--enter",
                    "--json",
                ]
            ],
        )

        self.calls.clear()
        code, data = self.post(
            "/send",
            {"backend": "orca", "action": "send", "target": "t1", "text": "npm test", "submit": False},
        )
        self.assertEqual(code, 200, data)
        self.assertNotIn("--enter", self.calls[0])

    def test_send_herdr_uses_hc_send_and_submit_true(self):
        self.backends = {"orca": None, "herdr": "/opt/homebrew/bin/hc", "iterm2": None}
        code, data = self.post(
            "/send", {"backend": "herdr", "action": "send", "target": "t7", "text": "hello"}
        )
        self.assertEqual(code, 200, data)
        self.assertEqual(self.calls, [["/opt/homebrew/bin/hc", "send", "t7", "hello"]])

        self.calls.clear()
        code, data = self.post(
            "/send",
            {"backend": "herdr", "action": "send", "target": "t7", "text": "hello", "submit": False},
        )
        self.assertEqual(code, 400)
        self.assertFalse(data["ok"])
        self.assertEqual(self.calls, [])

    def test_send_rejects_empty_text_and_blocked_command(self):
        code, data = self.post("/send", {"backend": "iterm2", "action": "send", "text": "   "})
        self.assertEqual(code, 400)
        code, data = self.post(
            "/send", {"backend": "iterm2", "action": "send", "text": "sudo rm -rf /"}
        )
        self.assertEqual(code, 400)
        self.assertEqual(self.calls, [])

    def test_send_requires_bearer_token(self):
        code, data = self.post(
            "/send", {"backend": "iterm2", "action": "send", "text": "hi"}, token=None
        )
        self.assertEqual(code, 401)
        self.assertEqual(self.calls, [])

    # --- /events auth & storage -----------------------------------------

    def test_events_require_bearer_token(self):
        code, data = self.post("/events", {"event": "stop"}, token=None)
        self.assertEqual(code, 401)
        self.assertFalse(data["ok"])
        code, data = self.post("/events", {"event": "stop"}, token="wrong-token")
        self.assertEqual(code, 401)
        code, data = self.get("/events", token=None)
        self.assertEqual(code, 401)
        code, data = self.get("/events", token="wrong-token")
        self.assertEqual(code, 401)
        self.assertFalse(os.path.exists(self.events_path))

    def test_post_events_stores_normalized_fields_with_monotonic_seq(self):
        code, first = self.post(
            "/events",
            {
                "event": "stop",
                "agent": "codex",
                "cwd": "/work/proj",
                "session_id": "sess-1",
                "summary": "All tests passed.",
            },
        )
        self.assertEqual(code, 200, first)
        self.assertTrue(first["ok"])
        ev1 = first["event"]
        self.assertEqual(ev1["seq"], 1)
        self.assertRegex(ev1["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
        self.assertEqual(ev1["agent"], "codex")
        self.assertEqual(ev1["event"], "stop")
        self.assertEqual(ev1["cwd"], "/work/proj")
        self.assertEqual(ev1["session_id"], "sess-1")
        self.assertEqual(ev1["summary"], "All tests passed.")
        self.assertNotIn("stop_hook_active", ev1)

        code, second = self.post("/events", {"event": "custom"})
        self.assertEqual(code, 200, second)
        ev2 = second["event"]
        self.assertEqual(ev2["seq"], 2)
        self.assertEqual(ev2["agent"], "claude-code")
        self.assertEqual(ev2["event"], "custom")
        self.assertEqual(ev2["summary"], "")

        # persisted as JSONL, oldest first
        with open(self.events_path, encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual([e["seq"] for e in lines], [1, 2])

    def test_post_events_accepts_raw_claude_code_hook_fields(self):
        payload = {
            "hook_event_name": "Stop",
            "session_id": "abc-123",
            "cwd": "/Users/heewon/proj",
            "transcript_path": "/tmp/transcript.jsonl",
            "permission_mode": "default",
            "stop_hook_active": False,
            "last_assistant_message": "Done!\n\n" + "x" * 600,
        }
        code, data = self.post("/events", payload)
        self.assertEqual(code, 200, data)
        ev = data["event"]
        self.assertEqual(ev["seq"], 1)
        self.assertEqual(ev["event"], "stop")
        self.assertEqual(ev["agent"], "claude-code")
        self.assertEqual(ev["session_id"], "abc-123")
        self.assertEqual(ev["cwd"], "/Users/heewon/proj")
        self.assertIs(ev["stop_hook_active"], False)
        self.assertLessEqual(len(ev["summary"]), 500)
        self.assertTrue(ev["summary"].startswith("Done! x"))
        self.assertTrue(ev["summary"].endswith("…"))

        # Notification hook: `message` becomes the summary
        code, data = self.post(
            "/events",
            {
                "hook_event_name": "Notification",
                "session_id": "abc-123",
                "cwd": "/Users/heewon/proj",
                "message": "Claude needs your permission to use Bash",
                "title": "Claude Code",
            },
        )
        self.assertEqual(code, 200, data)
        ev = data["event"]
        self.assertEqual(ev["seq"], 2)
        self.assertEqual(ev["event"], "notification")
        self.assertEqual(ev["summary"], "Claude needs your permission to use Bash")
        self.assertNotIn("stop_hook_active", ev)

        # SubagentStop -> subagent_stop, stop_hook_active true preserved
        code, data = self.post(
            "/events",
            {"hook_event_name": "SubagentStop", "session_id": "s2", "stop_hook_active": True},
        )
        self.assertEqual(code, 200, data)
        ev = data["event"]
        self.assertEqual(ev["seq"], 3)
        self.assertEqual(ev["event"], "subagent_stop")
        self.assertIs(ev["stop_hook_active"], True)

    def test_get_events_since_limit_cursor_and_latest_seq(self):
        for i in range(5):
            code, data = self.post("/events", {"event": "stop", "summary": f"turn {i + 1}"})
            self.assertEqual(code, 200, data)
            self.assertEqual(data["event"]["seq"], i + 1)

        code, data = self.get("/events")
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["latest_seq"], 5)
        self.assertEqual([e["seq"] for e in data["events"]], [1, 2, 3, 4, 5])

        code, data = self.get("/events?since=2&limit=2")
        self.assertEqual(code, 200)
        self.assertEqual(data["latest_seq"], 5)
        self.assertEqual([e["seq"] for e in data["events"]], [3, 4])

        # cursor at latest -> empty, latest_seq still accurate
        code, data = self.get("/events?since=5")
        self.assertEqual(code, 200)
        self.assertEqual(data["latest_seq"], 5)
        self.assertEqual(data["events"], [])

        # advance cursor in pages of 2 -> no gaps, no duplicates
        seen = []
        cursor = 0
        while True:
            code, page = self.get(f"/events?since={cursor}&limit=2")
            self.assertEqual(code, 200)
            if not page["events"]:
                break
            seen.extend(e["seq"] for e in page["events"])
            cursor = page["events"][-1]["seq"]
        self.assertEqual(seen, [1, 2, 3, 4, 5])

        # invalid query parameter -> 400
        code, data = self.get("/events?since=abc")
        self.assertEqual(code, 400)
        self.assertFalse(data["ok"])
        code, data = self.get("/events?limit=xyz")
        self.assertEqual(code, 400)

    def test_get_events_default_and_max_limit(self):
        for i in range(130):
            bridge.append_event(bridge.normalize_event_payload({"event": "custom", "summary": f"e{i}"}))
        code, data = self.get("/events")
        self.assertEqual(code, 200)
        self.assertEqual(data["latest_seq"], 130)
        self.assertEqual(len(data["events"]), 20)
        self.assertEqual(data["events"][0]["seq"], 1)
        self.assertEqual(data["events"][-1]["seq"], 20)

        code, data = self.get("/events?limit=500")
        self.assertEqual(code, 200)
        self.assertEqual(len(data["events"]), 100)
        self.assertEqual(data["events"][0]["seq"], 1)
        self.assertEqual(data["events"][-1]["seq"], 100)

        code, data = self.get("/events?limit=0")
        self.assertEqual(code, 200)
        self.assertEqual(len(data["events"]), 1)

    def test_event_store_retention_keeps_newest_200(self):
        for i in range(205):
            ev = bridge.append_event(bridge.normalize_event_payload({"event": "custom", "summary": f"e{i}"}))
            self.assertEqual(ev["seq"], i + 1)
        with open(self.events_path, encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(lines), 200)
        self.assertEqual([e["seq"] for e in lines], list(range(6, 206)))
        code, data = self.get("/events?since=0&limit=100")
        self.assertEqual(code, 200)
        self.assertEqual(data["latest_seq"], 205)
        self.assertEqual(data["events"][0]["seq"], 6)
        self.assertEqual(data["events"][-1]["seq"], 105)
        # seq keeps increasing across reloads of the file
        ev = bridge.append_event(bridge.normalize_event_payload({"event": "custom"}))
        self.assertEqual(ev["seq"], 206)

    def test_event_store_ignores_corrupt_lines_and_normalizes_names(self):
        with open(self.events_path, "w", encoding="utf-8") as fh:
            fh.write("not json\n")
            fh.write(json.dumps({"seq": 4, "event": "stop", "summary": "kept"}) + "\n")
        code, data = self.post("/events", {"hook_event_name": "PreToolUse"})
        self.assertEqual(code, 200, data)
        self.assertEqual(data["event"]["seq"], 5)
        self.assertEqual(data["event"]["event"], "pre_tool_use")
        self.assertEqual(bridge.normalize_event_name("SubagentStop"), "subagent_stop")
        self.assertEqual(bridge.normalize_event_name("notification"), "notification")

    def test_unknown_post_path_is_404(self):
        code, data = self.post("/nope", {"backend": "iterm2"})
        self.assertEqual(code, 404)


class HookCliTest(unittest.TestCase):
    """Black-box tests for --install-claude-hook, --uninstall-claude-hook and --emit-event."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = self._tmpdir.name
        self.settings_path = os.path.join(self.home, ".claude", "settings.json")
        self.script = str(REPO_ROOT / "bridge.py")
        self.env = os.environ.copy()
        self.env["HOME"] = self.home
        for key in (
            "BRIDGE_TOKEN",
            "BRIDGE_TOKEN_FILE",
            "AGENT_BRIDGE_EVENTS",
            "AGENT_BRIDGE_CLAUDE_SETTINGS",
            "CLAUDE_CONFIG_DIR",
            "AGENT_BRIDGE_PORT",
            "BRIDGE_PORT",
        ):
            self.env.pop(key, None)

        self._orig_token = bridge.TOKEN
        self._orig_events_env = os.environ.get("AGENT_BRIDGE_EVENTS")
        self.events_path = os.path.join(self.home, "events.jsonl")
        os.environ["AGENT_BRIDGE_EVENTS"] = self.events_path
        bridge.TOKEN = TOKEN

        self.server = None
        self.thread = None

    def tearDown(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
        bridge.TOKEN = self._orig_token
        if self._orig_events_env is None:
            os.environ.pop("AGENT_BRIDGE_EVENTS", None)
        else:
            os.environ["AGENT_BRIDGE_EVENTS"] = self._orig_events_env
        self._tmpdir.cleanup()

    def run_bridge(self, *args, input_text=None, env=None, timeout=10):
        return subprocess.run(
            [sys.executable, self.script, *args],
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env or self.env,
            cwd=self.home,
        )

    def write_settings(self, data=None, raw=None):
        os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
        if raw is not None:
            text = raw
        else:
            text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        with open(self.settings_path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return text

    def read_settings(self):
        with open(self.settings_path, encoding="utf-8") as fh:
            return json.load(fh)

    @staticmethod
    def agent_bridge_hooks(settings, event):
        found = []
        for group in settings.get("hooks", {}).get(event, []):
            for hook in group.get("hooks", []):
                cmd = hook.get("command", "")
                if "--emit-event" in cmd and ("bridge.py" in cmd or "agent-bridge" in cmd):
                    found.append(hook)
        return found

    def test_install_merges_idempotently_and_uninstall_removes_only_ours(self):
        original = {
            "model": "opus",
            "permissions": {"allow": ["Bash(git status)"]},
            "hooks": {
                "Stop": [
                    {"matcher": "", "hooks": [{"type": "command", "command": "echo user-stop-hook"}]}
                ],
                "PreToolUse": [
                    {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo pre"}]}
                ],
            },
        }
        original_raw = self.write_settings(original)

        res = self.run_bridge("--install-claude-hook")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("settings.json", res.stdout)

        merged = self.read_settings()
        self.assertEqual(merged["model"], "opus")
        self.assertEqual(merged["permissions"], original["permissions"])
        self.assertEqual(merged["hooks"]["PreToolUse"], original["hooks"]["PreToolUse"])

        stop_hooks = self.agent_bridge_hooks(merged, "Stop")
        self.assertEqual(len(stop_hooks), 1)
        self.assertEqual(stop_hooks[0]["type"], "command")
        self.assertIn(self.script, stop_hooks[0]["command"])
        self.assertTrue(stop_hooks[0]["command"].endswith("--emit-event stop"))
        self.assertEqual(stop_hooks[0]["timeout"], 5)
        self.assertEqual(len(merged["hooks"]["Stop"]), 2)
        self.assertEqual(
            merged["hooks"]["Stop"][0],
            {"matcher": "", "hooks": [{"type": "command", "command": "echo user-stop-hook"}]},
        )

        notif_hooks = self.agent_bridge_hooks(merged, "Notification")
        self.assertEqual(len(notif_hooks), 1)
        self.assertTrue(notif_hooks[0]["command"].endswith("--emit-event notification"))

        backup_path = self.settings_path + ".bak"
        self.assertTrue(os.path.exists(backup_path))
        with open(backup_path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original_raw)

        # Second install is a no-op (idempotent) and keeps the original backup.
        res = self.run_bridge("--install-claude-hook")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.read_settings(), merged)
        self.assertEqual(len(self.agent_bridge_hooks(self.read_settings(), "Stop")), 1)
        self.assertEqual(len(self.agent_bridge_hooks(self.read_settings(), "Notification")), 1)
        with open(backup_path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original_raw)

        # A stale agent-bridge command (old path) is replaced, never duplicated.
        stale = self.read_settings()
        for event in ("Stop", "Notification"):
            for group in stale["hooks"][event]:
                for hook in group.get("hooks", []):
                    if "--emit-event" in hook.get("command", ""):
                        hook["command"] = f"/old/agent-bridge/bridge.py --emit-event {event.lower()}"
        self.write_settings(stale)
        res = self.run_bridge("--install-claude-hook")
        self.assertEqual(res.returncode, 0, res.stderr)
        repaired = self.read_settings()
        stop_hooks = self.agent_bridge_hooks(repaired, "Stop")
        self.assertEqual(len(stop_hooks), 1)
        self.assertIn(self.script, stop_hooks[0]["command"])
        self.assertEqual(len(self.agent_bridge_hooks(repaired, "Notification")), 1)
        self.assertEqual(repaired["hooks"]["Stop"][0]["hooks"][0]["command"], "echo user-stop-hook")

        # Uninstall removes only agent-bridge entries, restoring the original structure.
        res = self.run_bridge("--uninstall-claude-hook")
        self.assertEqual(res.returncode, 0, res.stderr)
        restored = self.read_settings()
        self.assertEqual(restored, original)

        # Uninstall again is a no-op.
        res = self.run_bridge("--uninstall-claude-hook")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.read_settings(), original)

    def test_install_creates_missing_settings_and_uninstall_cleans_up(self):
        self.assertFalse(os.path.exists(self.settings_path))
        res = self.run_bridge("--install-claude-hook")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = self.read_settings()
        self.assertEqual(len(self.agent_bridge_hooks(data, "Stop")), 1)
        self.assertEqual(len(self.agent_bridge_hooks(data, "Notification")), 1)
        self.assertFalse(os.path.exists(self.settings_path + ".bak"))

        res = self.run_bridge("--uninstall-claude-hook")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.read_settings(), {})

    def test_install_refuses_to_clobber_invalid_settings_json(self):
        raw = "{ this is not json\n"
        self.write_settings(raw=raw)
        res = self.run_bridge("--install-claude-hook")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not valid JSON", res.stderr)
        with open(self.settings_path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), raw)
        self.assertFalse(os.path.exists(self.settings_path + ".bak"))

    def test_install_preserves_user_hooks_sharing_a_group_with_agent_bridge(self):
        user_hook = {"type": "command", "command": "echo keep-me"}
        stale_ab = {"type": "command", "command": "/old/bridge.py --emit-event stop"}
        original = {
            "hooks": {
                "Stop": [{"matcher": "", "hooks": [user_hook, stale_ab]}],
                "Notification": [
                    {"matcher": "permission_prompt", "hooks": [dict(stale_ab, command="/old/bridge.py --emit-event notification")]}
                ],
            }
        }
        self.write_settings(original)
        res = self.run_bridge("--install-claude-hook")
        self.assertEqual(res.returncode, 0, res.stderr)
        merged = self.read_settings()
        self.assertEqual(merged["hooks"]["Stop"][0]["hooks"], [user_hook])
        self.assertEqual(len(self.agent_bridge_hooks(merged, "Stop")), 1)
        self.assertEqual(len(merged["hooks"]["Notification"]), 1)

        res = self.run_bridge("--uninstall-claude-hook")
        self.assertEqual(res.returncode, 0, res.stderr)
        restored = self.read_settings()
        self.assertEqual(restored["hooks"]["Stop"], [{"matcher": "", "hooks": [user_hook]}])
        self.assertNotIn("Notification", restored["hooks"])

    def _start_events_server(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True
        )
        self.thread.start()
        return self.server.server_address[1]

    def _write_token_file(self):
        token_dir = os.path.join(self.home, ".config", "agent-bridge")
        os.makedirs(token_dir, exist_ok=True)
        with open(os.path.join(token_dir, "token"), "w", encoding="utf-8") as fh:
            fh.write(TOKEN + "\n")

    def test_emit_event_posts_raw_hook_json_and_exits_zero(self):
        port = self._start_events_server()
        self._write_token_file()
        env = dict(self.env)
        env["AGENT_BRIDGE_PORT"] = str(port)
        hook_stdin = json.dumps(
            {
                "session_id": "abc-123",
                "transcript_path": "/tmp/t.jsonl",
                "cwd": "/Users/heewon/proj",
                "hook_event_name": "Stop",
                "stop_hook_active": False,
                "last_assistant_message": "Finished the task.",
            }
        )
        res = self.run_bridge("--emit-event", "stop", input_text=hook_stdin, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/events?since=0",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(data["latest_seq"], 1)
        self.assertEqual(len(data["events"]), 1)
        ev = data["events"][0]
        self.assertEqual(ev["seq"], 1)
        self.assertEqual(ev["event"], "stop")
        self.assertEqual(ev["agent"], "claude-code")
        self.assertEqual(ev["session_id"], "abc-123")
        self.assertEqual(ev["cwd"], "/Users/heewon/proj")
        self.assertEqual(ev["summary"], "Finished the task.")
        self.assertIs(ev["stop_hook_active"], False)

        # Empty stdin still emits the named event with defaults.
        res = self.run_bridge("--emit-event", "notification", input_text="", env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual([e["seq"] for e in data["events"]], [1, 2])
        self.assertEqual(data["events"][1]["event"], "notification")
        self.assertEqual(data["events"][1]["summary"], "")

    def test_emit_event_never_fails_when_server_unreachable(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()

        self._write_token_file()
        env = dict(self.env)
        env["AGENT_BRIDGE_PORT"] = str(dead_port)

        started = time.monotonic()
        res = self.run_bridge(
            "--emit-event", "stop", input_text=json.dumps({"session_id": "s1"}), env=env, timeout=6
        )
        elapsed = time.monotonic() - started
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "")
        self.assertEqual(res.stderr, "")
        self.assertLess(elapsed, 5.0)

        # Garbage stdin / invalid port / missing token: still exits 0 silently.
        res = self.run_bridge("--emit-event", "stop", input_text="not json at all", env=env, timeout=6)
        self.assertEqual(res.returncode, 0)
        env_bad_port = dict(env)
        env_bad_port["AGENT_BRIDGE_PORT"] = "not-a-port"
        res = self.run_bridge("--emit-event", "stop", input_text="{}", env=env_bad_port, timeout=6)
        self.assertEqual(res.returncode, 0)

        no_token_home = tempfile.TemporaryDirectory()
        try:
            env_no_token = dict(env)
            env_no_token["HOME"] = no_token_home.name
            res = self.run_bridge("--emit-event", "stop", input_text="{}", env=env_no_token, timeout=6)
            self.assertEqual(res.returncode, 0)
        finally:
            no_token_home.cleanup()


if __name__ == "__main__":
    unittest.main()
