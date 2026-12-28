# Homebrew formula template for agent-bridge.
#
# Optional install path (install.sh is the simplest):
#   brew tap ive2go/agent-bridge https://github.com/ive2go/agent-bridge
#   brew install ive2go/agent-bridge/agent-bridge
#   brew services start agent-bridge
#
# When cutting a new release: tag it (e.g. v0.2.0), then update `url` and `sha256`:
#   curl -fsSL https://github.com/ive2go/agent-bridge/archive/refs/tags/v0.2.0.tar.gz | sha256sum
class AgentBridge < Formula
  desc "Zero-dependency local bridge daemon for Orca, Herdr (hc), and iTerm2"
  homepage "https://github.com/ive2go/agent-bridge"
  url "https://github.com/ive2go/agent-bridge/archive/refs/tags/v0.2.0.tar.gz"
  sha256 "50ed91fdc841f1e2d42d3c72b50e2b18122e6088ac218a3a3d9235314a5f4621"
  license "MIT"
  head "https://github.com/ive2go/agent-bridge.git", branch: "main"

  # /usr/bin/python3 ships with the Xcode Command Line Tools (required by Homebrew on macOS).
  uses_from_macos "python"

  def install
    libexec.install "bridge.py"
    chmod 0755, libexec/"bridge.py"

    (bin/"agent-bridge").write <<~BASH
      #!/bin/bash
      set -euo pipefail

      PREFIX="#{prefix}"
      LOG="$PREFIX/var/log/agent-bridge.log"
      TOKEN_FILE="${BRIDGE_TOKEN_FILE:-$HOME/.config/agent-bridge/token}"
      HOST="${BRIDGE_HOST:-127.0.0.1}"
      PORT="${BRIDGE_PORT:-8765}"

      die() { echo "agent-bridge: $*" >&2; exit 1; }

      health() {
        python3 - "$HOST" "$PORT" <<'PY' 2>/dev/null
      import sys, urllib.request
      host, port = sys.argv[1], sys.argv[2]
      try:
          with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=2) as r:
              print(r.read().decode("utf-8", "replace"))
      except Exception:
          sys.exit(1)
      PY
      }

      cmd="${1:-status}"
      shift || true
      case "$cmd" in
        start|stop|restart)
          exec brew services "$cmd" agent-bridge
          ;;
        status)
          echo "agent-bridge (Homebrew) — http://$HOST:$PORT"
          brew services info agent-bridge 2>/dev/null || brew services list | grep -E '^agent-bridge' || true
          if h="$(health)"; then
            echo "health: OK"
            echo "detail: $h"
          else
            echo "health: not responding"
          fi
          echo "token : $TOKEN_FILE"
          ;;
        logs)
          [ -f "$LOG" ] || die "log file not found: $LOG (start it with: brew services start agent-bridge)"
          if [ "${1:-}" = "-f" ]; then tail -n 100 -f "$LOG"; else tail -n 100 "$LOG"; fi
          ;;
        token)
          [ -s "$TOKEN_FILE" ] || die "token file not found: $TOKEN_FILE (create it: mkdir -p ~/.config/agent-bridge && openssl rand -hex 24 > ~/.config/agent-bridge/token && chmod 600 ~/.config/agent-bridge/token)"
          cat "$TOKEN_FILE"
          ;;
        url)
          echo "http://$HOST:$PORT"
          if command -v tailscale >/dev/null 2>&1; then
            funnel="$(tailscale funnel status 2>/dev/null | grep -Eo 'https://[^ )]+' | head -n 1 || true)"
            if [ -n "$funnel" ]; then echo "Tailscale Funnel: $funnel"; fi
          fi
          ;;
        version|--version|-V) exec "#{libexec}/bridge.py" --version ;;
        events)
          [ -s "$TOKEN_FILE" ] || die "token file not found: $TOKEN_FILE"
          python3 - "$HOST" "$PORT" "$TOKEN_FILE" <<'PY'
      import json, sys, urllib.request
      host, port, token_file = sys.argv[1], sys.argv[2], sys.argv[3]
      token = open(token_file, encoding="utf-8").read().strip()
      headers = {"Authorization": f"Bearer {token}"}
      base = f"http://{host}:{port}/events"
      try:
          req = urllib.request.Request(base + "?since=2147483647&limit=1", headers=headers)
          with urllib.request.urlopen(req, timeout=5) as r:
              meta = json.loads(r.read().decode("utf-8", "replace"))
          latest = int(meta.get("latest_seq") or 0)
          since = max(0, latest - 20)
          req = urllib.request.Request(f"{base}?since={since}&limit=20", headers=headers)
          with urllib.request.urlopen(req, timeout=5) as r:
              data = json.loads(r.read().decode("utf-8", "replace"))
      except Exception as exc:
          print(f"agent-bridge: cannot reach {base} ({exc})", file=sys.stderr)
          sys.exit(1)
      events = data.get("events", [])
      print(f"latest_seq={data.get('latest_seq', 0)}  events={len(events)}")
      for ev in events:
          line = "#" + str(ev.get("seq", "?")) + "  " + str(ev.get("ts", "")) + "  " + str(ev.get("event", "")) + "  " + str(ev.get("agent", ""))
          if ev.get("session_id"):
              line += "  session=" + str(ev["session_id"])
          if ev.get("cwd"):
              line += "  cwd=" + str(ev["cwd"])
          print(line)
          if ev.get("summary"):
              print("    " + str(ev["summary"]))
      PY
          ;;
        hook)
          case "${1:-}" in
            install) exec python3 "#{opt_libexec}/bridge.py" --install-claude-hook ;;
            uninstall) exec python3 "#{opt_libexec}/bridge.py" --uninstall-claude-hook ;;
            *) die "usage: agent-bridge hook <install|uninstall>" ;;
          esac
          ;;
        run) exec "#{libexec}/bridge.py" ;;
        help|-h|--help)
          echo "Usage: agent-bridge [status|start|stop|restart|logs [-f]|token|url|events|hook install|hook uninstall|version|run]"
          ;;
        *) die "unknown command: $cmd (try: agent-bridge help)" ;;
      esac
    BASH
    chmod 0755, bin/"agent-bridge"
  end

  service do
    run [opt_libexec/"bridge.py"]
    keep_alive true
    process_type :background
    log_path var/"log/agent-bridge.log"
    error_log_path var/"log/agent-bridge.log"
    environment_variables BRIDGE_HOST: "127.0.0.1",
                          BRIDGE_PORT: "8765",
                          BRIDGE_TOKEN_FILE: "#{Dir.home}/.config/agent-bridge/token"
  end

  def caveats
    <<~EOS
      Create a token if you don't have one (install.sh writes the same path):
        mkdir -p ~/.config/agent-bridge
        openssl rand -hex 24 > ~/.config/agent-bridge/token
        chmod 600 ~/.config/agent-bridge/token

      Start the background service (launchd via brew services):
        brew services start agent-bridge

      Register the Claude Code Stop/Notification hooks (backs up settings.json to
      settings.json.bak and merges only agent-bridge entries):
        agent-bridge hook install

      Show recent agent-turn events:
        agent-bridge events

      Expose it to the internet only when needed:
        tailscale funnel --bg 8765
    EOS
  end

  test do
    port = free_port
    ENV["BRIDGE_TOKEN"] = "homebrew-test-token"
    ENV["BRIDGE_PORT"] = port.to_s
    pid = spawn(libexec/"bridge.py", out: File::NULL, err: File::NULL)
    begin
      sleep 1
      output = shell_output("curl -fsS http://127.0.0.1:#{port}/health")
      assert_match "\"ok\": true", output
      assert_match "\"version\": \"#{version}\"", output
      assert_match "agent-bridge", shell_output("#{bin}/agent-bridge version")
    ensure
      Process.kill("TERM", pid)
      Process.wait(pid)
    end
  end
end
