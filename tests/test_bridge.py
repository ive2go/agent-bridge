#!/usr/bin/env python3
"""Unit tests for agent-bridge (stdlib only).

Run with:  python3 -m unittest discover -s tests -v
"""
import json
import pathlib
import subprocess
import sys
import threading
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

    # --- /health ---------------------------------------------------------

    def test_health_keeps_fields_and_lists_key_endpoint(self):
        code, data = self.get_health()
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["service"], "agent-bridge")
        self.assertEqual(data["version"], "0.1.1")
        self.assertEqual(data["backends"], {"orca": False, "herdr": False, "iterm2": True})
        self.assertIn("POST /key", data["endpoints"])
        self.assertIn("POST /send", data["endpoints"])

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

    def test_unknown_post_path_is_404(self):
        code, data = self.post("/nope", {"backend": "iterm2"})
        self.assertEqual(code, 404)


if __name__ == "__main__":
    unittest.main()
