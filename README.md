# agent-bridge

외부(폰·클라우드 에이전트)에서 내 Mac/Linux 의 터미널 세션을 안전하게 조종할 수 있게 해 주는
**의존성 제로(zero-dependency) 로컬 브리지 데몬**입니다. Python 3 표준 라이브러리만 사용합니다.

- **지원 백엔드(자동 감지)**: [Orca](https://orca.so)(`orca` / `orca-ide`), Herdr(`hc` / `herdr`), iTerm2(`osascript`, macOS)
- **로컬 바인딩**: 기본 `127.0.0.1:8765` — 외부에는 필요할 때 [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) 같은 터널로만 노출
- **인증**: 모든 요청(헬스체크 제외)에 `Authorization: Bearer <token>` 필수
- **자동 실행**: macOS `launchd`(`RunAtLoad` + `KeepAlive`, 재부팅/로그인 시 자동 시작), Linux `systemd --user`(없으면 `nohup` 폴백)
- **키 전송 + 자동 제출**: `POST /key` 로 `enter` · `esc` · `ctrl-c` · 방향키 등을 보내고, `POST /send` 는 텍스트 입력 뒤 Enter(CR)를 자동으로 눌러 Claude Code · Codex · agy 같은 TUI 입력창에서도 바로 제출합니다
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

- 토큰은 `openssl rand -hex 24` 로 무작위 생성되며, **재설치해도 기존 토큰을 덮어쓰지 않습니다.**
- 설치 후 `http://127.0.0.1:8765/health` 로 응답을 확인합니다.
- `~/.local/bin` 이 `PATH` 에 없으면 안내 문구를 출력합니다.

> **v0.1.0 → v0.1.1 업그레이드**: 위와 같은 원라인 명령을 다시 실행하세요. 기존 토큰은 유지되고 데몬만 새 버전으로 재시작됩니다.
> ```bash
> curl -fsSL https://raw.githubusercontent.com/ive2go/agent-bridge/main/install.sh | bash
> ```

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
agent-bridge uninstall   # 데몬 정지 + 설치 파일·토큰·로그 제거
```

### API

헬스체크만 인증이 없고, 나머지는 모두 `Authorization: Bearer <TOKEN>` 헤더가 필요합니다.

```bash
TOKEN="$(agent-bridge token)"

# 1) 헬스체크 (인증 불필요)
curl -s http://127.0.0.1:8765/health
# {"ok": true, "service": "agent-bridge", "version": "0.1.1",
#  "backends": {"orca": true, "herdr": false, "iterm2": true},
#  "endpoints": ["GET /health", "GET /sessions", "POST /read", "POST /send", "POST /key"]}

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
```

| 메서드 | 경로 | 인증 | 바디 / 설명 |
| --- | --- | --- | --- |
| `GET` | `/health` | ❌ | 서비스 상태와 감지된 백엔드, 엔드포인트 목록 |
| `GET` | `/sessions` | ✅ | 활성/우선 백엔드의 세션 목록 |
| `POST` | `/read` | ✅ | `{"backend": "orca\|herdr\|iterm2", "target": "..."}` — 세션 출력 읽기 |
| `POST` | `/send` | ✅ | `{"backend": "...", "action": "launch\|send", "target": "...", "text": "...", "submit": true}` |
| `POST` | `/key` | ✅ | `{"backend": "orca\|herdr\|iterm2", "target": "...", "key": "enter"}` — 허용된 키 하나 전송 |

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

### 환경 변수

| 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `BRIDGE_HOST` | `127.0.0.1` | 바인딩 주소 (가급적 그대로 두세요) |
| `BRIDGE_PORT` | `8765` | 포트 |
| `BRIDGE_TOKEN` | — | 토큰 직접 지정 (파일보다 우선) |
| `BRIDGE_TOKEN_FILE` | `~/.config/agent-bridge/token` | 토큰 파일 경로 |
| `BRIDGE_TIMEOUT` | `20` | 백엔드 CLI 실행 타임아웃(초) |

---

## 3. 보안 노트

- **`127.0.0.1` 바인딩**: 기본적으로 로컬에서만 접속할 수 있습니다. 외부 노출은 Tailscale Funnel 처럼 인증·암호화된 터널을 통해서만 하세요. 공유기 포트포워딩으로 8765 포트를 직접 열지 마세요.
- **Bearer 토큰**: `GET /health` 를 제외한 모든 요청에 필요하며, 상수 시간 비교(`hmac.compare_digest`)로 검사합니다. 토큰은 채팅·이슈·스크린샷에 올리지 말고 비밀 입력 카드나 비밀 관리자를 이용하세요.
- **토큰 파일 권한**: `~/.config/agent-bridge/token` 은 `chmod 600`(소유자만 읽기/쓰기)으로 생성됩니다.
- **안전 필터**: 파괴적인 명령 패턴을 차단하지만 **샌드박스가 아닙니다.** 브리지에 접근할 수 있는 상대는 토큰이 허용하는 만큼 터미널을 다룰 수 있다고 보고, 토큰은 반드시 비밀로 유지하세요.
- **Tailscale Funnel**: 켜면 해당 `.ts.net` 주소가 인터넷에 공개됩니다. 필요할 때만 켜고, 안 쓸 때는 끄세요. (토큰 인증이 앞에서 막아 주지만, 토큰을 모르는 요청에는 모두 401로 응답합니다.)

---

## 4. Homebrew (선택)

저장소에 `Formula/agent-bridge.rb` 템플릿이 들어 있습니다. `v0.1.1` 릴리스가 태그되어 있으므로 아래처럼 tap 으로 설치할 수 있습니다.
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

- `agent-bridge status|start|stop|restart|logs|token|url|version` CLI 도 함께 설치됩니다.
- 새 릴리스를 낼 때는 태그를 만든 뒤 `Formula/agent-bridge.rb` 의 `url`(버전)과 `sha256` 을 갱신하세요:
  ```bash
  curl -fsSL https://github.com/ive2go/agent-bridge/archive/refs/tags/v0.1.1.tar.gz | sha256sum
  ```

---

## 5. 변경 이력

- **v0.1.1** — `POST /key` 추가(`enter` · `esc` · `ctrl-c` · `tab` · `ctrl-u` · `backspace` · `space` · 방향키), `POST /send` 기본 자동 제출(`submit: true`) — iTerm2 는 `newline NO` 입력 후 0.15초 뒤 CR 전송으로 Claude Code / Codex / agy TUI 에서도 제출됨. Herdr 는 `hc send` / `hc keys`, Orca 는 `--enter` 토글. `GET /health` 에 `endpoints` 추가.
- **v0.1.0** — 최초 릴리스.

### 개발 · 테스트

```bash
python3 -m py_compile bridge.py
python3 -m unittest discover -s tests -v
bash -n install.sh
```

---

## 6. 삭제

```bash
agent-bridge uninstall
```

데몬을 멈추고 launchd/systemd 등록, 설치 파일, CLI 래퍼, 토큰, 로그를 모두 제거합니다.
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
agent-bridge status
tailscale funnel --bg 8765   # optional: expose via Tailscale Funnel (run manually)
```

Endpoints: `GET /health`, `GET /sessions`, `POST /read`, `POST /send` (auto-submits with `"submit": true` by
default), `POST /key` (`enter`, `esc`, `ctrl-c`, `tab`, `ctrl-u`, `backspace`, `space`, arrow keys) — see the API
table above.
Security: loopback-only binding, Bearer token (`chmod 600` token file), hmac-compared, safety filter
(not a sandbox). MIT licensed.

---

## License

[MIT](LICENSE) © 2026 ive2go
