# 2중 완료 감시 워처 예제 (2-layer completion watcher)

`check.sh` 는 agent-bridge 로 원격 터미널의 **Claude Code 작업 완료**를 놓치지 않도록 설계된 주기 실행(예: 5분) 감시 스크립트 예제입니다. POSIX `sh` 와 `python3` 표준 라이브러리만 쓰므로 `curl` · `jq` 가 없거나 네트워크가 제한된 감시 샌드박스에서도 동작합니다.

[cron](#cron) · [systemd timer](#systemd-user-timer) · [launchd](#launchd-macos) · AI 비서의 정기 점검처럼 "주기적으로 실행되고 **종료 코드**로 상태를 알려 주는" 어떤 실행기에도 붙일 수 있습니다.

## 왜 2중 감지인가

`Stop` 훅 이벤트만 기다리는 감시자는 훅이 오지 않으면 **영원히 기다릴 수 있습니다.** 훅은 데몬 재시작 중이거나, 훅을 설치하기 전에 이미 시작한 세션이거나, 네트워크가 잠깐 끊겼을 때 누락될 수 있습니다. 그래서 이 워처는 두 겹으로 확인합니다.

| 계층 | 확인 방법 | 감지 조건 | `reason` |
| --- | --- | --- | --- |
| 1차 (기본) | `GET /events?since=<last_seq>&limit=20` | `stop` · `notification` · `subagent_stop` · `custom` 훅 이벤트 | `hook_event` |
| 2차 (폴백) | `POST /read` → 마지막 60줄 | Claude Code 완료 라인(`✻/✽/✶/✳ … for … · done`)이 이전 지문과 달라짐 | `screen_fallback` |

- **1차**: `agent-bridge hook install` 로 등록한 Claude Code `Stop` / `Notification` 훅이 남긴 이벤트를 `last_seq` 이후부터 읽습니다. 이벤트가 있으면 화면 완료 라인 지문도 함께 맞춰 두고 `pending` 에 기록한 뒤 **exit 0**.
- **2차**: 훅을 못 받았을 때를 대비해 `POST /read` 로 화면 마지막 60줄을 읽습니다. 완료 라인을 SHA-256 앞 16자리 지문(`last_screen_done`)으로 기억해 두고, **지문이 바뀐 경우에만** `pending` 에 기록하고 **exit 0**.
- **첫 실행**: 비교할 기준이 없으므로 지금 보이는 완료 라인을 기준선(`last_screen_done`)으로만 조용히 기록하고 **exit 1**. 예전 턴의 완료 라인으로 잘못 울리지 않습니다.
- **중복 방지**: 1차가 울린 순간 화면 지문도 함께 동기화하므로, 다음 실행에서 같은 완료 라인이 2차 폴백으로 다시 울리지 않습니다.
- **유실 방지**: 감지 결과는 `state/cursor.json` 의 `pending` 에 남습니다. 소비자가 `pending` 을 지우기 전까지는 다음 실행에서도 같은 `pending` 을 **다시 출력(exit 0)** 하므로, 한 번 감지한 완료를 놓치지 않습니다.

## 요구 사항

- POSIX `sh` (`/bin/sh`) 와 `python3` (표준 라이브러리만 사용, `curl`/`jq` 불필요)
- agent-bridge 데몬 (v0.2.0 이상 — `GET /events` · `POST /read` · `POST /events` 제공)
- 완료 이벤트를 즉시 받으려면 Claude Code 쪽에 훅 등록: `agent-bridge hook install`

## 환경 변수

| 변수 | 필수 | 기본값 | 설명 |
| --- | --- | --- | --- |
| `AGENT_BRIDGE_URL` | ✅ | — | agent-bridge 주소. 예: `https://<your-host>.ts.net` (Tailscale Funnel) 또는 `http://127.0.0.1:8765` |
| `AGENT_BRIDGE_TOKEN` | ✅ | — | Bearer 토큰 (`agent-bridge token` 출력값) |
| `AGENT_BRIDGE_BACKEND` | | `iterm2` | 2차 `POST /read` 에 쓸 백엔드 (`iterm2` · `orca` · `herdr`) |
| `AGENT_BRIDGE_TARGET` | | `""` (빈 문자열) | 세션 타깃. iTerm2 백엔드는 사용하지 않음 |
| `WATCHER_STATE` | | `<스크립트 옆>/state/cursor.json` | 커서·기준선·`pending` 상태 파일 경로 (상대 경로는 현재 작업 디렉터리 기준) |

`AGENT_BRIDGE_URL` 이 비어 있거나 `http://` · `https://` 로 시작하지 않으면, 또는 `AGENT_BRIDGE_TOKEN` 이 비어 있으면 요청을 보내지 않고 **exit 2** 로 끝납니다.

## 수동 실행

```bash
cd examples/watcher
export AGENT_BRIDGE_URL="https://<your-host>.ts.net"   # 또는 http://127.0.0.1:8765
export AGENT_BRIDGE_TOKEN="$(agent-bridge token)"
sh check.sh; echo "exit=$?"
```

종료 코드가 `0` 이면 stdout 으로 이런 JSON 한 줄이 나옵니다.

```json
{"reason": "screen_fallback", "source": "https://<your-host>.ts.net/read", "observed_at": "2026-01-01T00:00:00+00:00", "last_seq": 3, "screen_done_fp": "0123456789abcdef", "screen_done_line": "✻ Cooked for 1m 23s · done"}
```

## 종료 코드

| 코드 | 의미 | 할 일 |
| --- | --- | --- |
| `0` | 새 훅 이벤트(`hook_event`) 또는 화면 완료 폴백(`screen_fallback`) 감지 | stdout JSON을 읽어 처리(사용자 보고 등)한 뒤 [`pending` 을 지웁니다](#처리-후-pending-지우기) |
| `1` | 조용함 (변화 없음, 또는 첫 기준선 기록) | 아무것도 하지 않음 |
| `2` | 관찰 오류 (환경 변수 누락, 연결 실패, 401/400 응답, 상태 파일 손상 등) | stderr 메시지를 확인하고 기록 |

## 상태 파일 (`state/cursor.json`)

```json
{
  "last_seq": 3,
  "last_screen_done": "0123456789abcdef",
  "pending": { "reason": "hook_event", "events": [ ... ] }
}
```

- `last_seq` — 마지막으로 처리한 `/events` 이벤트 번호. 다음 실행은 `since=last_seq` 부터 읽습니다. 한 번에 20개를 넘는 이벤트가 쌓이면 페이지 단위로 나눠 읽어 건너뛰지 않습니다.
- `last_screen_done` — 마지막으로 본 Claude Code 완료 라인의 지문. 2차 폴백의 중복 방지 기준.
- `pending` — 아직 소비자가 처리하지 않은 감지 결과. 있으면 다음 실행은 서버를 다시 호출하지 않고 이 값을 그대로 다시 출력하고 exit 0 합니다.

파일은 임시 파일에 쓴 뒤 이름을 바꾸는 방식으로 원자적으로 갱신합니다.

## 처리 후 `pending` 지우기

`pending` 은 **처리(보고·알림 등)를 마친 뒤 소비자가 직접** 지웁니다. 지우지 않으면 같은 감지가 계속 다시 보고됩니다(의도된 동작 — 전달 누락 방지). `last_seq` 와 `last_screen_done` 은 그대로 두세요.

```bash
python3 -c '
import json, os
p = os.environ.get("WATCHER_STATE", "examples/watcher/state/cursor.json")
with open(p, encoding="utf-8") as f:
    state = json.load(f)
state.pop("pending", None)
with open(p, "w", encoding="utf-8") as f:
    json.dump(state, f)
'
```

## 주기 실행 예시

아래 예시는 5분마다 실행하지만, `check.sh` 는 주기에 의존하지 않습니다. 토큰은 파일에서 읽어오고, 로그는 원하는 경로로 바꾸세요.

### cron

```cron
*/5 * * * * cd "$HOME/agent-bridge-watcher" && AGENT_BRIDGE_URL="https://<your-host>.ts.net" AGENT_BRIDGE_TOKEN="$(cat "$HOME/.config/agent-bridge/token")" /bin/sh check.sh >> "$HOME/.local/state/agent-bridge-watcher.log" 2>&1
```

### systemd (user timer)

`~/.config/agent-bridge/watcher.env` 에 환경 변수를 적어 두세요 (`chmod 600`).

```ini
AGENT_BRIDGE_URL=https://<your-host>.ts.net
AGENT_BRIDGE_TOKEN=<your-token>
```

`~/.config/systemd/user/agent-bridge-watcher.service`:

```ini
[Unit]
Description=agent-bridge 2-layer completion watcher

[Service]
Type=oneshot
Environment=WATCHER_STATE=%h/.local/state/agent-bridge-watcher/cursor.json
EnvironmentFile=%h/.config/agent-bridge/watcher.env
ExecStart=/bin/sh %h/agent-bridge-watcher/check.sh
```

`~/.config/systemd/user/agent-bridge-watcher.timer`:

```ini
[Unit]
Description=Run agent-bridge completion watcher every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now agent-bridge-watcher.timer
journalctl --user -u agent-bridge-watcher.service -n 20 --no-pager
```

### launchd (macOS)

`~/Library/LaunchAgents/io.agentbridge.watcher.plist` (토큰은 plist 대신 `agent-bridge token` 파일에서 읽습니다):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>io.agentbridge.watcher</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>-c</string>
    <string>export AGENT_BRIDGE_TOKEN="$(cat "$HOME/.config/agent-bridge/token")"; exec /bin/sh "$HOME/agent-bridge-watcher/check.sh"</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>AGENT_BRIDGE_URL</key>
    <string>https://&lt;your-host&gt;.ts.net</string>
  </dict>
  <key>StartInterval</key>
  <integer>300</integer>
  <key>StandardOutPath</key>
  <string>/tmp/agent-bridge-watcher.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/agent-bridge-watcher.err</string>
</dict>
</plist>
```

```bash
launchctl load ~/Library/LaunchAgents/io.agentbridge.watcher.plist
```

### AI 비서의 정기 점검에 붙이기

주기적으로 명령을 실행할 수 있는 AI 비서(스케줄된 작업 등)에 이 스크립트를 붙일 때의 처리 규칙:

- **exit 0** → stdout 의 JSON 한 줄을 읽어 `reason`(`hook_event` / `screen_fallback`)과 `events` 또는 `screen_done_line` 을 사용자에게 짧게 보고하고, 처리 후 `pending` 을 지웁니다.
- **exit 1** → 아무 변화 없음. 조용히 넘어갑니다.
- **exit 2** → 관찰 오류. stderr 를 보고하고, 서버·토큰 상태를 확인합니다.

## 즉시(1초 이내) 알림이 필요하면

이 워처는 **5분 주기 폴백**이 목적입니다. 훅이 정상 동작할 때 **1초 안에 push 알림**(Telegram · Slack webhook 등)을 받고 싶다면, Claude Code `Stop` 훅에 짧은 webhook 명령을 함께 걸어 두세요. `agent-bridge hook install` 이 등록하는 `--emit-event stop` 항목 옆에 추가하면 됩니다.

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "curl -fsS --max-time 4 -X POST \"https://api.telegram.org/bot<BOT_TOKEN>/sendMessage\" -d chat_id=<CHAT_ID> -d text=\"Claude Code turn finished\" || true",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

- `curl` 이 실패하거나 느려도 `|| true` · 짧은 `timeout` 덕분에 Claude Code 는 기다리지 않습니다.
- 반대로 webhook 이 누락되거나 데몬이 재시작된 경우에도 이 워처의 2차 폴백이 최대 5분 안에 완료를 잡아 줍니다.

## 테스트

저장소 루트에서:

```bash
bash -n examples/watcher/check.sh
python3 -m unittest discover -s tests -v
```

---

## English

`check.sh` is a small, dependency-free (POSIX `sh` + Python 3 stdlib) example watcher that detects when a **Claude Code** turn finishes on a machine running `agent-bridge`, using two layers so a dropped hook never causes an infinite wait:

1. **Primary — hook events:** `GET /events?since=<last_seq>&limit=20`; fires (`exit 0`, `"reason": "hook_event"`) on `stop`, `notification`, `subagent_stop`, or `custom`.
2. **Failsafe — screen fallback:** `POST /read`; scans the last 60 lines for a Claude Code completion line (`✻/✽/✶/✳ … for … · done`). The line is fingerprinted (SHA-256 prefix, `last_screen_done`) so an unchanged line stays quiet. The first run records the baseline quietly (`exit 1`). A changed line fires `"reason": "screen_fallback"`.

### Environment variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `AGENT_BRIDGE_URL` | ✅ | — | Bridge URL, e.g. `https://<your-host>.ts.net` or `http://127.0.0.1:8765` |
| `AGENT_BRIDGE_TOKEN` | ✅ | — | Bearer token (`agent-bridge token`) |
| `AGENT_BRIDGE_BACKEND` | | `iterm2` | Backend for `POST /read` (`iterm2`, `orca`, `herdr`) |
| `AGENT_BRIDGE_TARGET` | | `""` | Session target (unused by the iTerm2 backend) |
| `WATCHER_STATE` | | `<script dir>/state/cursor.json` | Cursor/baseline/pending state file |

### Exit codes

- `0` — new hook event or screen completion detected; JSON is printed to stdout and stored in `pending`.
- `1` — quiet (no change, or first-time baseline recorded).
- `2` — observation error (missing env vars, unreachable daemon, 401/400 response, corrupt state).

### State & pending

State is written atomically to `state/cursor.json` (`last_seq`, `last_screen_done`, `pending`). While `pending` is present, the watcher re-reports the same pending result (exit 0) without re-querying the server, so a missed delivery is never dropped. After handling the result, clear `pending` but keep `last_seq` and `last_screen_done`:

```bash
python3 -c '
import json, os
p = os.environ.get("WATCHER_STATE", "examples/watcher/state/cursor.json")
with open(p, encoding="utf-8") as f:
    state = json.load(f)
state.pop("pending", None)
with open(p, "w", encoding="utf-8") as f:
    json.dump(state, f)
'
```

### Scheduling

Run `check.sh` every 5 minutes from cron, a systemd user timer, a launchd `StartInterval`, or an AI assistant's scheduled check (see the Korean section above for full unit files). For sub-second push notifications, also attach a short-timeout webhook (Telegram/Slack) to the Claude Code `Stop` hook; this watcher is the failsafe layer behind it.

### Tests

```bash
bash -n examples/watcher/check.sh
python3 -m unittest discover -s tests -v
```
