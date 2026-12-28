# agent-bridge

외부(폰·클라우드 에이전트)에서 내 Mac/Linux 의 터미널 세션을 안전하게 조종할 수 있게 해 주는
**의존성 제로(zero-dependency) 로컬 브리지 데몬**입니다. Python 3 표준 라이브러리만 사용합니다.

- **지원 백엔드(자동 감지)**: [Orca](https://orca.so)(`orca` / `orca-ide`), Herdr(`hc` / `herdr`), iTerm2(`osascript`, macOS)
- **로컬 바인딩**: 기본 `127.0.0.1:8765` — 외부에는 필요할 때 [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) 같은 터널로만 노출
- **인증**: 모든 요청(헬스체크 제외)에 `Authorization: Bearer <token>` 필수
- **자동 실행**: macOS `launchd`(`RunAtLoad` + `KeepAlive`, 재부팅/로그인 시 자동 시작), Linux `systemd --user`(없으면 `nohup` 폴백)
- **키 전송 + 자동 제출**: `POST /key` 로 `enter` · `esc` · `ctrl-c` · 방향키 등을 보내고, `POST /send` 는 텍스트 입력 뒤 Enter(CR)를 자동으로 눌러 Claude Code · Codex · agy 같은 TUI 입력창에서도 바로 제출합니다
- **턴 완료 이벤트 (v0.2.0)**: Claude Code `Stop` · `Notification` 훅이 `POST /events` 로 턴 종료를 기록하고, 감시자는 `GET /events?since=<seq>` 커서 폴링으로 화면 파싱 없이 1초 안에 완료를 감지합니다
- **안전 필터**: `rm -rf /`, `sudo rm`, `mkfs`, `dd if=`, `shutdown`/`reboot` 등 파괴적 명령 차단

---

## 1. 원라인 설치

```bash
curl -fsSL https://raw.githubusercontent.com/ive2go/agent-bridge/main/install.sh | bash
```

설치 스크립트가 하는 일:

| 항목 | 경로 |
| --- | --- |
| 브리지 본체 | `~/.local/share/agent-bridge/bridge.py` |
| 토큰 (자동 생성, 재설치 시 유지) | `~/.config/agent-bridge/token` (`chmod 600`) |
| CLI 래퍼 | `~/.local/bin/agent-bridge` |
| macOS 자동 실행 | `~/Library/LaunchAgents/io.agentbridge.daemon.plist` (로그: `~/Library/Logs/agent-bridge.log`) |
| Linux 자동 실행 | `~/.config/systemd/user/agent-bridge.service` (systemd 없으면 nohup + PID 파일, 로그: `~/.local/state/agent-bridge/agent-bridge.log`) |
| 이벤트 저장소 (첫 이벤트 때 생성) | `~/.local/share/agent-bridge/events.jsonl` (최근 200개 유지) |

- 토큰은 `openssl rand -hex 24` 로 무작위 생성되며, **재설치해도 기존 토큰을 덮어쓰지 않습니다.**
- 설치 후 `http://127.0.0.1:8765/health` 로 응답을 확인합니다.
- `~/.local/bin` 이 `PATH` 에 없으면 안내 문구를 출력합니다.

> **v0.1.x → v0.2.0 업그레이드**: 위와 같은 원라인 명령을 다시 실행한 뒤, Claude Code 훅을 한 번 등록하세요. 기존 토큰과 설정은 유지되고 데몬만 새 버전으로 재시작됩니다.
> ```bash
> curl -fsSL https://raw.githubusercontent.com/ive2go/agent-bridge/main/install.sh | bash
> agent-bridge hook install
> ```
> `agent-bridge hook install` 은 `~/.claude/settings.json` 의 기존 설정·훅을 보존한 채 `hooks.Stop` · `hooks.Notification` 에 agent-bridge 항목만 추가합니다(수정 전 파일은 `settings.json.bak` 으로 백업).

### (선택) 외부 접속 — Tailscale Funnel

설치 스크립트는 Tailscale 설정을 **자동으로 바꾸지 않습니다.** 필요할 때 직접 아래 한 줄만 실행하세요:

```bash
tailscale funnel --bg 8765
```

- 고정 HTTPS 주소 확인: `tailscale funnel status` (예: `https://<machine>.<tailnet>.ts.net`)
- 끄기: `tailscale funnel --https=443 off` 또는 `tailscale funnel reset`

> Tailscale 이 없다면? https://tailscale.com/download 에서 설치하거나, `cloudflared tunnel --url http://127.0.0.1:8765` 같은 다른 터널을 써도 됩니다.

---

## 2. 사용법

```bash
agent-bridge status      # 데몬 상태 · 로컬 주소 · 감지된 백엔드
agent-bridge start       # 백그라운드 데몬 시작
agent-bridge stop        # 정지
agent-bridge restart     # 재시작
agent-bridge logs        # 최근 로그 100줄  (agent-bridge logs -f 로 실시간 추적)
agent-bridge token       # Bearer 토큰 출력
agent-bridge url         # 로컬 주소 (+ Funnel URL 이 있으면 함께 출력)
agent-bridge events      # 최근 에이전트 이벤트 표시 (--since N --limit N --json)
agent-bridge hook install    # Claude Code Stop/Notification 훅 자동 등록
agent-bridge hook uninstall  # agent-bridge 훅 항목만 제거
agent-bridge uninstall   # 데몬 정지 + 설치 파일·토큰·로그·Claude 훅 제거
```

### API

헬스체크만 인증이 없고, 나머지는 모두 `Authorization: Bearer <TOKEN>` 헤더가 필요합니다.

```bash
TOKEN="$(agent-bridge token)"

# 1) 헬스체크 (인증 불필요)
curl -s http://127.0.0.1:8765/health
# {"ok": true, "service": "agent-bridge", "version": "0.2.0",
#  "backends": {"orca": true, "herdr": false, "iterm2": true},
#  "endpoints": ["GET /health", "GET /sessions", "POST /read", "POST /send", "POST /key",
#                "POST /events", "GET /events"]}

# 2) 세션 목록
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8765/sessions

# 3) 세션 화면 읽기
curl -s -X POST http://127.0.0.1:8765/read \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"backend": "orca", "target": "worktree-1"}'

# 4) 프롬프트/명령 보내기 (기본 submit=true → 텍스트 입력 후 Enter 자동 제출)
curl -s -X POST http://127.0.0.1:8765/send \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"backend": "orca", "action": "launch", "target": "worktree-1", "text": "테스트 실행하고 결과 알려줘"}'

# 입력만 하고 제출은 나중에 (CR 을 보내지 않음)
curl -s -X POST http://127.0.0.1:8765/send \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"backend": "iterm2", "action": "send", "target": "", "text": "초안만 입력", "submit": false}'

# 5) 키 하나 보내기 — Enter(제출) · Esc · Ctrl-C
curl -s -X POST http://127.0.0.1:8765/key \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"backend": "iterm2", "target": "", "key": "enter"}'

curl -s -X POST http://127.0.0.1:8765/key \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"backend": "iterm2", "key": "esc"}'

curl -s -X POST http://127.0.0.1:8765/key \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"backend": "iterm2", "key": "ctrl-c"}'

# 6) 이벤트 기록 — 정규화 필드로 보내기
curl -s -X POST http://127.0.0.1:8765/events \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"event": "stop", "agent": "claude-code", "cwd": "/Users/me/proj", "session_id": "abc", "summary": "작업 완료"}'

# Claude Code 훅 stdin JSON 을 그대로 보내도 됩니다 (hook_event_name 등 자동 정규화)
curl -s -X POST http://127.0.0.1:8765/events \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"hook_event_name": "Stop", "session_id": "abc", "cwd": "/Users/me/proj", "stop_hook_active": false, "last_assistant_message": "작업 완료"}'

# 7) 커서 폴링 — since 이후의 새 이벤트를 오래된 순으로 반환
curl -s -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8765/events?since=0&limit=20"
# {"ok": true, "latest_seq": 2, "events": [{"seq": 1, ...}, {"seq": 2, ...}]}
```

| 메서드 | 경로 | 인증 | 바디 / 설명 |
| --- | --- | --- | --- |
| `GET` | `/health` | ❌ | 서비스 상태와 감지된 백엔드, 엔드포인트 목록 |
| `GET` | `/sessions` | ✅ | 활성/우선 백엔드의 세션 목록 |
| `POST` | `/read` | ✅ | `{"backend": "orca\|herdr\|iterm2", "target": "..."}` — 세션 출력 읽기 |
| `POST` | `/send` | ✅ | `{"backend": "...", "action": "launch\|send", "target": "...", "text": "...", "submit": true}` |
| `POST` | `/key` | ✅ | `{"backend": "orca\|herdr\|iterm2", "target": "...", "key": "enter"}` — 허용된 키 하나 전송 |
| `POST` | `/events` | ✅ | 이벤트 1건 저장 → `{"ok": true, "event": {...}}` (정규화 필드 또는 Claude Code 훅 JSON) |
| `GET` | `/events` | ✅ | `?since=<seq>&limit=<n>` → `{"ok": true, "latest_seq": N, "events": [...]}` |

- `backend` 를 생략하면 `orca → herdr → iterm2` 순으로 설치된 첫 백엔드를 자동 선택합니다.
- `action` 기본값은 `"launch"`(에이전트 실행: `claude -p ...`), `"send"` 는 현재 세션에 텍스트/명령 입력.
- **자동 제출 (`submit`, 기본 `true`)** — `"send"` 로 보낸 텍스트가 TUI 입력창에 머물지 않고 바로 제출됩니다.
  - **iTerm2**: `write text "..." newline NO` 로 본문을 입력 → `0.15`초 대기 → `write text (ASCII character 13) newline NO` 로 CR 을 따로 보냄 (bracketed paste 로 들어간 본문과 제출이 분리되어 Claude Code · Codex · agy 에서도 확실히 제출됨). `submit: false` 면 CR 을 보내지 않습니다.
  - **Orca**: `orca terminal send --enter --json` 가 붙고, `submit: false` 면 `--enter` 없이 입력만 합니다.
  - **Herdr (`hc`)**: `hc send <terminal> <text>` 가 붙여넣기와 Enter 를 한 번에 처리합니다. `hc send` 는 Enter 를 생략할 수 없어 `submit: false` 는 `400` 을 반환합니다.
- **`/key` 허용 키** (대소문자 무관, 목록 밖의 키는 `400`):
  - `enter` / `return` → CR `0x0D`, `esc` / `escape` → ESC `0x1B`, `ctrl-c` / `ctrl+c` → `0x03`, `tab` → `0x09`, `ctrl-u` / `ctrl+u` → `0x15`, `backspace` → `0x7F`, `space` → 공백, `up` → `ESC [ A`, `down` → `ESC [ B`, `left` → `ESC [ D`, `right` → `ESC [ C`
  - **iTerm2**: 세션 PTY 에 제어/이스케이프 바이트를 `write text (ASCII character N) newline NO` (여러 바이트는 `&` 로 연결)로 직접 기록 — **Accessibility(손쉬운 사용) 권한 불필요**, 화면이 잠겨 있거나 백그라운드여도 동작
  - **Herdr**: `hc keys <terminal> <key>` (Enter 없이 키만)
  - **Orca**: `orca terminal send --text <제어 바이트> --json` — `--enter` 없이 `--text` 를 PTY 에 그대로 기록
- `target` 은 iTerm2 백엔드에서 쓰이지 않고 항상 현재 창의 현재 세션(`current session of current window`)을 대상으로 합니다 (v0.1.0과 동일).
- 백엔드별 CLI 호출:
  - **Orca**: `orca terminal list … --json`, `orca terminal read …`, `orca terminal send …`, `orca agent launch --agent claude …`
  - **Herdr**: `hc ls`, `hc read <target> --lines 100`, `hc send <target> <text>`, `hc keys <target> <key>`, `hc run --bg --name <target> …`
  - **iTerm2**: `osascript` 로 `iTerm2` 현재 세션 읽기/쓰기 (`write text … newline NO`, 키는 `ASCII character N`, 제출은 CR)

### Claude Code Stop 훅 + 이벤트 (v0.2.0)

Claude Code 가 턴을 마칠 때(`Stop`)와 입력·권한을 기다릴 때(`Notification`) 1초 안에 이벤트가 기록되도록, `~/.claude/settings.json` 에 훅 두 개를 안전하게 병합합니다.

```bash
agent-bridge hook install     # hooks.Stop + hooks.Notification 병합 (settings.json.bak 백업)
agent-bridge hook uninstall   # agent-bridge 항목만 제거 (다른 설정·훅은 그대로)
agent-bridge events           # 최근 이벤트 보기 (--since N --limit N --json)
```

- **보존 · 멱등**: 기존 `model` · `permissions` · 다른 이벤트 훅 · 같은 그룹의 사용자 훅까지 그대로 둡니다. 여러 번 실행해도 agent-bridge 훅은 이벤트당 딱 1개이며, 위치(경로)가 바뀌었으면 최신 명령으로 교체됩니다. JSON 이 깨져 있으면 파일을 건드리지 않고 오류로 멈춥니다.
- 설치되는 항목 예시 (`~/.claude/settings.json`):
  ```json
  {
    "hooks": {
      "Stop": [
        {
          "matcher": "",
          "hooks": [
            {
              "type": "command",
              "command": "python3 /Users/me/.local/share/agent-bridge/bridge.py --emit-event stop",
              "timeout": 5
            }
          ]
        }
      ],
      "Notification": [
        {
          "matcher": "",
          "hooks": [
            {
              "type": "command",
              "command": "python3 /Users/me/.local/share/agent-bridge/bridge.py --emit-event notification",
              "timeout": 5
            }
          ]
        }
      ]
    }
  }
  ```
- **`--emit-event <name>`** (훅이 호출하는 송신기): stdin 으로 받은 Claude Code 훅 JSON(없으면 빈 객체)에 `event` 를 붙여 `http://127.0.0.1:${AGENT_BRIDGE_PORT:-8765}/events` 로 POST 합니다. 토큰은 `~/.config/agent-bridge/token` 에서 읽고, **타임아웃 2초 · 어떤 실패에도 조용히 `exit 0`** 으로 끝나므로 데몬이 꺼져 있어도 Claude Code 를 막지 않습니다.
- **이벤트 필드** (`~/.local/share/agent-bridge/events.jsonl`, JSONL, 쓰기마다 최근 200개만 유지, `AGENT_BRIDGE_EVENTS` 로 경로 변경):

| 필드 | 설명 |
| --- | --- |
| `seq` | 1부터 시작하는 단조 증가 정수 (파일을 다시 읽어도 이어짐) |
| `ts` | 서버 기록 시각, ISO 8601 UTC (예: `2026-12-28T11:09:18.103Z`) |
| `agent` | 기본 `"claude-code"` |
| `event` | 소문자 snake_case — `stop`, `notification`, `subagent_stop`, `custom` 등 (`hook_event_name` 의 `Stop`/`SubagentStop` 도 자동 변환) |
| `cwd` | 훅이 전달한 작업 디렉터리 |
| `session_id` | Claude Code 세션 ID |
| `summary` | `summary` → `last_assistant_message` → `message` 순으로 고른 요약 (공백 정리 후 최대 500자, 넘치면 `…`) |
| `stop_hook_active` | 전달된 경우에만 포함되는 불리언 |

- **`GET /events`**: `since` 기본 `0`, `limit` 기본 `20` 최대 `100`. `seq > since` 인 이벤트를 **오래된 순**으로 최대 `limit` 개 돌려주고, `latest_seq` 는 저장소의 가장 최근 `seq`(비어 있으면 `0`)입니다. `since=0` 은 `seq` 1부터의 전체 보관 이력을 뜻하므로, 새 이벤트만 받으려면 첫 응답의 `latest_seq` 를 커서로 잡으세요.
- **감시자 커서 패턴** (화면 파싱 없이 턴 종료 감지):
  ```python
  import json, time, urllib.request

  TOKEN = open("~/.config/agent-bridge/token").read().strip()
  BASE = "http://127.0.0.1:8765/events"

  def poll(since, limit=50):
      req = urllib.request.Request(f"{BASE}?since={since}&limit={limit}",
                                   headers={"Authorization": f"Bearer {TOKEN}"})
      return json.load(urllib.request.urlopen(req, timeout=10))

  cursor = poll(10**9, 1)["latest_seq"]      # 지금 이후의 새 이벤트만 감시
  while True:
      data = poll(cursor)
      for ev in data["events"]:            # 오래된 순, seq > cursor
          cursor = ev["seq"]
          if ev["event"] == "stop":
              print("turn done:", ev["session_id"], ev["summary"][:80])
      time.sleep(1)
  ```
- 감시 대상이 하나뿐이면 `curl` 로도 충분합니다:
  ```bash
  curl -s -H "Authorization: Bearer $(agent-bridge token)" \
    "http://127.0.0.1:8765/events?since=$SINCE&limit=20"
  ```

### 2중 완료 감시 워처 예제 (`examples/watcher/`)

`Stop` 훅이 누락되거나(데몬 재시작, 훅 설치 전에 시작한 세션, 네트워크 순단) 해도 영원히 기다리지 않도록,
**1차 `GET /events` 훅 이벤트 + 2차 `POST /read` 화면 완료 라인 폴백**을 함께 쓰는 5분 주기 감시 스크립트 예제가 [`examples/watcher/`](examples/watcher/) 에 있습니다.
POSIX `sh` + `python3` 표준 라이브러리만 사용하므로 `curl` · `jq` 없이도 동작합니다.

```bash
AGENT_BRIDGE_URL="https://<your-host>.ts.net" \
AGENT_BRIDGE_TOKEN="$(agent-bridge token)" \
sh examples/watcher/check.sh; echo "exit=$?"   # 0 = 새 이벤트/완료, 1 = 변화 없음, 2 = 관찰 오류
```

- cron · systemd timer · launchd · AI 비서의 정기 점검에 그대로 붙일 수 있습니다.
- 감지 결과는 `state/cursor.json` 의 `pending` 에 남고, 처리 후 소비자가 지웁니다.
- 즉시(1초 이내) push 알림이 필요하면 `Stop` 훅에 webhook/Telegram 전송을 함께 걸고, 이 워처는 폴백으로 둡니다.

자세한 설명과 설정 예시는 [`examples/watcher/README.md`](examples/watcher/README.md) 를 참고하세요.

### 환경 변수

| 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `BRIDGE_HOST` | `127.0.0.1` | 바인딩 주소 (가급적 그대로 두세요) |
| `BRIDGE_PORT` | `8765` | 서버 포트 |
| `BRIDGE_TOKEN` | — | 토큰 직접 지정 (파일보다 우선) |
| `BRIDGE_TOKEN_FILE` | `~/.config/agent-bridge/token` | 토큰 파일 경로 |
| `BRIDGE_TIMEOUT` | `20` | 백엔드 CLI 실행 타임아웃(초) |
| `AGENT_BRIDGE_EVENTS` | `~/.local/share/agent-bridge/events.jsonl` | 이벤트 저장소 경로 (테스트·분리용) |
| `AGENT_BRIDGE_PORT` | `BRIDGE_PORT` → `8765` | `--emit-event` 송신기가 붙을 로컬 포트 (`agent-bridge events` CLI 도 `BRIDGE_PORT` 사용) |
| `AGENT_BRIDGE_CLAUDE_SETTINGS` | `~/.claude/settings.json` | 훅 설치 대상 파일 직접 지정 (`CLAUDE_CONFIG_DIR` 도 지원) |

---

## 3. 보안 노트

- **`127.0.0.1` 바인딩**: 기본적으로 로컬에서만 접속할 수 있습니다. 외부 노출은 Tailscale Funnel 처럼 인증·암호화된 터널을 통해서만 하세요. 공유기 포트포워딩으로 8765 포트를 직접 열지 마세요.
- **Bearer 토큰**: `GET /health` 를 제외한 모든 요청에 필요하며, 상수 시간 비교(`hmac.compare_digest`)로 검사합니다. 토큰은 채팅·이슈·스크린샷에 올리지 말고 비밀 입력 카드나 비밀 관리자를 이용하세요.
- **토큰 파일 권한**: `~/.config/agent-bridge/token` 은 `chmod 600`(소유자만 읽기/쓰기)으로 생성됩니다.
- **안전 필터**: 파괴적인 명령 패턴을 차단하지만 **샌드박스가 아닙니다.** 브리지에 접근할 수 있는 상대는 토큰이 허용하는 만큼 터미널을 다룰 수 있다고 보고, 토큰은 반드시 비밀로 유지하세요.
- **Tailscale Funnel**: 켜면 해당 `.ts.net` 주소가 인터넷에 공개됩니다. 필요할 때만 켜고, 안 쓸 때는 끄세요. (토큰 인증이 앞에서 막아 주지만, 토큰을 모르는 요청에는 모두 401로 응답합니다.)

---

## 4. Homebrew (선택)

저장소에 `Formula/agent-bridge.rb` 템플릿이 들어 있습니다. `v0.2.0` 릴리스가 태그되어 있으므로 아래처럼 tap 으로 설치할 수 있습니다.
(원라인 `install.sh` 가 가장 간단하며, Homebrew 는 `brew services` 로 관리하고 싶을 때만 쓰세요.)

```bash
brew tap ive2go/agent-bridge https://github.com/ive2go/agent-bridge
brew install ive2go/agent-bridge/agent-bridge

# 토큰 준비 (install.sh 와 같은 경로를 사용)
mkdir -p ~/.config/agent-bridge
openssl rand -hex 24 > ~/.config/agent-bridge/token
chmod 600 ~/.config/agent-bridge/token

brew services start agent-bridge
```

- `agent-bridge status|start|stop|restart|logs|token|url|version|events|hook` CLI 도 함께 설치됩니다.
- 새 릴리스를 낼 때는 태그를 만든 뒤 `Formula/agent-bridge.rb` 의 `url`(버전)과 `sha256` 을 갱신하세요:
  ```bash
  curl -fsSL https://github.com/ive2go/agent-bridge/archive/refs/tags/v0.2.0.tar.gz | sha256sum
  ```

---

## 5. 변경 이력

- **v0.2.0** — **턴 완료 이벤트 추가**: `POST /events` · `GET /events?since=<seq>&limit=<n>` (Bearer 인증, 오래된 순 커서 폴링, `latest_seq`), `~/.local/share/agent-bridge/events.jsonl` 에 최근 200개 보관(단조 `seq`, ISO 8601 UTC `ts`, `agent`, `event`, `cwd`, `session_id`, `summary` 최대 500자, `stop_hook_active`). Claude Code `Stop` · `Notification` 훅을 안전하게 병합·제거하는 `--install-claude-hook` / `--uninstall-claude-hook` (`agent-bridge hook install|uninstall`, `settings.json.bak` 백업, 기존 설정·훅 보존, 멱등), 절대 실패하지 않는 훅 송신기 `--emit-event <name>` (2초 타임아웃, 네트워크 오류 시에도 `exit 0`). `agent-bridge events` CLI 추가, `GET /health` 의 `endpoints` 에 `POST /events` · `GET /events` 추가(버전 `0.2.0`). `agent-bridge uninstall` 이 등록된 Claude 훅도 함께 제거합니다. 테스트 32개.
- **v0.1.1** — `POST /key` 추가(`enter` · `esc` · `ctrl-c` · `tab` · `ctrl-u` · `backspace` · `space` · 방향키), `POST /send` 기본 자동 제출(`submit: true`) — iTerm2 는 `newline NO` 입력 후 0.15초 뒤 CR 전송으로 Claude Code / Codex / agy TUI 에서도 제출됨. Herdr 는 `hc send` / `hc keys`, Orca 는 `--enter` 토글. `GET /health` 에 `endpoints` 추가.
- **v0.1.0** — 최초 릴리스.

### 개발 · 테스트

```bash
python3 -m py_compile bridge.py
python3 -m unittest discover -s tests -v
bash -n install.sh
bash -n examples/watcher/check.sh
```

---

## 6. 삭제

```bash
agent-bridge uninstall
```

데몬을 멈추고 launchd/systemd 등록, 설치 파일, CLI 래퍼, 토큰, 로그, `~/.claude/settings.json` 의 agent-bridge 훅 항목을 모두 제거합니다.
Tailscale Funnel 은 자동으로 바뀌지 않으니 필요하면 `tailscale funnel --https=443 off` 로 따로 끄세요.

---

## English

**agent-bridge** is a zero-dependency local bridge daemon (Python 3 stdlib only) that lets a remote agent
safely inspect and drive terminal sessions in **Orca**, **Herdr (`hc`)**, or **iTerm2**. It binds to
`127.0.0.1:8765`, requires a Bearer token on every endpoint except `GET /health`, blocks destructive
commands, and installs itself as a background service (`launchd` on macOS with `RunAtLoad` + `KeepAlive`,
`systemd --user` or a `nohup` fallback on Linux).

```bash
curl -fsSL https://raw.githubusercontent.com/ive2go/agent-bridge/main/install.sh | bash
agent-bridge hook install    # Claude Code Stop/Notification hooks -> POST /events
agent-bridge status
tailscale funnel --bg 8765   # optional: expose via Tailscale Funnel (run manually)
```

Endpoints: `GET /health`, `GET /sessions`, `POST /read`, `POST /send` (auto-submits with `"submit": true` by
default), `POST /key` (`enter`, `esc`, `ctrl-c`, `tab`, `ctrl-u`, `backspace`, `space`, arrow keys),
`POST /events` (store a turn event; accepts normalized fields or raw Claude Code hook JSON), and
`GET /events?since=<seq>&limit=<n>` (events with `seq > since`, oldest-to-newest, plus `latest_seq`; default
`limit=20`, max `100`). Events are kept in `~/.local/share/agent-bridge/events.jsonl` (last 200). The hook
sender `bridge.py --emit-event <name>` posts hook stdin JSON to `/events` with a 2 s timeout and always exits 0
(so a stopped daemon never breaks Claude Code). `bridge.py --install-claude-hook` / `--uninstall-claude-hook`
merge or remove only the agent-bridge entries under `hooks.Stop` and `hooks.Notification` in
`~/.claude/settings.json` (backup: `settings.json.bak`, idempotent, preserves all other settings/hooks).
A 2-layer polling watcher example (`GET /events` hook events plus a `POST /read` screen-completion
fallback, exit codes `0`/`1`/`2`) lives in [`examples/watcher/`](examples/watcher/) for cron, systemd
timers, launchd, or AI assistant scheduled checks.
Security: loopback-only binding, Bearer token (`chmod 600` token file), hmac-compared, safety filter
(not a sandbox). MIT licensed.

---

## License

[MIT](LICENSE) © 2026 ive2go
