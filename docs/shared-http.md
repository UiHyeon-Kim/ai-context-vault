# 공유 HTTP 서버로 메모리 사용량 줄이기

여러 AI 앱이나 세션이 각각 Basic Memory를 실행한다면, 로컬 서버 하나를 공유하는 방식으로 바꿀 수 있습니다. Markdown 원본·프로젝트·검색 DB와 모델을 그대로 사용합니다. 기존 [stdio 구성](setup.md)은 한 앱만 쓰거나 중앙 서버가 필요 없는 경우 계속 사용할 수 있습니다.

이 문서는 macOS의 **Basic Memory 1.1.0** 운영 사례(2026-12-19)를 기반으로 합니다. 예시 파일 자체의 신규 설치, 다른 버전, Windows·Linux는 별도 검증이 필요합니다. 이 저장소는 자체 MCP 서버나 백그라운드 설치 프로그램을 제공하지 않습니다.

## 연결 구조

```mermaid
flowchart TD
    C["Codex · Claude Code CLI"] -->|HTTP| H
    D["Claude Desktop"] -->|stdio| P["mcp-proxy"]
    P -->|Streamable HTTP| H["Basic Memory · localhost"]
    W["ChatGPT 웹 · dots"] <--> T["기존 보안 터널"]
    T -->|HTTP| H
    A["macOS launchd"] -.-> H
    A -.-> T
    H <--> V["Markdown Vault"]
    H <--> DB["SQLite 검색 인덱스"]
    H --> E["로컬 임베딩 모델"]
```

서버 주소는 `http://127.0.0.1:47820/mcp`입니다. Codex와 Claude Code CLI는 직접 연결하고 Claude Desktop의 로컬 stdio 인터페이스에는 가벼운 HTTP 클라이언트 중계를 둡니다. 터널은 기존 외부 연결을 유지하며 요청을 같은 서버로 전달합니다. 외부 클라이언트가 Mac의 루프백 포트에 직접 접속하는 구조는 아닙니다.

stdio마다 Python 프로세스와 모델·DB 연결 캐시가 생길 수 있습니다. 같은 DB 파일을 읽는다고 메모리 캐시까지 자동으로 공유되는 것은 아닙니다. 서버 하나를 사용하면 모델을 프로세스 단위로 재사용할 수 있습니다. 그 대신 서버가 중단되면 연결한 모든 AI에 영향을 주며, 요청이 몰리면 지연이 증가할 수 있습니다.

## 1. 기존 설정 보존

- 먼저 기존 Vault 원본과 Basic Memory 설정, 검색 데이터의 정합 백업을 준비합니다. [백업·복구 안내](maintenance.md)를 참고하세요. 실행 중인 SQLite DB 파일만 복사해서 완전한 백업이라고 가정하지 않습니다.
- 기존 프로젝트 ID와 경로, 모델 이름·차원·캐시, Basic Memory 실행 파일과 환경을 기록합니다. 이미 등록된 프로젝트를 새로 추가하거나 DB를 초기화하지 않습니다.
- Codex, Claude Code, Claude Desktop, 터널 프로필과 LaunchAgent를 비공개 위치에 백업합니다. 파일 소유권·권한과 체크섬을 기록하고 변경 전후의 대상 항목만 비교합니다.
- `basic-memory --version`, `basic-memory mcp --help`, `basic-memory project list`로 확인합니다. 우선 기존 서버와 포트 소유자를 확인하세요. 서버가 이미 있다면 새 서버를 시작하지 말고 같은 주소와 프로젝트 제한을 확인합니다.

버전 업그레이드와 검색 모델 변경은 연결 방식 변경과 분리합니다. 작업 중인 세션을 강제 종료하지 않고 각 앱의 작업이 끝난 후 순차 전환합니다.

## 2. 서버 하나 사용하기

Basic Memory 1.1.0의 명령 예시입니다. 기존 HTTP 서버가 없다면 등록된 프로젝트와 동일한 실행 환경에서 시작합니다.

```sh
basic-memory mcp --transport streamable-http \
  --host 127.0.0.1 --port 47820 --path /mcp --project ai-vault
```

테스트 실행 또는 LaunchAgent 자동 실행 중 하나만 선택합니다. 예시의 프로젝트 ID는 자신의 등록 이름으로 맞춥니다. 기존 검색 설정을 읽기 위해 서버의 HOME, 설정 경로와 환경 변수를 기존 실행 환경과 일치시켜야 합니다.

로그인 시 자동 시작이 필요하면 [HTTP LaunchAgent 예시](../examples/com.example.ai-vault-http.plist)를 사용합니다. 모든 자리표시자를 절대 경로로 바꾸고 로그 디렉터리를 준비한 뒤 사용자 LaunchAgents 디렉터리에 설치합니다. 이미 관리 중인 서버라면 기존 서비스를 재사용하고 같은 포트의 두 번째 서비스를 추가하지 않습니다.

```sh
plutil -lint "$HOME/Library/LaunchAgents/com.example.ai-vault-http.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.example.ai-vault-http.plist"
launchctl print "gui/$(id -u)/com.example.ai-vault-http"
lsof -nP -iTCP:47820 -sTCP:LISTEN
```

위 명령은 새 LaunchAgent를 등록할 때만 사용합니다. `RunAtLoad`와 `KeepAlive`로 로그인 시 시작 및 서버 종료 후 재실행을 설정합니다. TCP 수신 여부만 확인하지 말고 다음 단계에서 MCP 도구 목록과 실제 읽기를 확인하세요.

## 3. AI별 순차 전환

한 클라이언트의 변경·새 세션 확인이 끝난 다음 다음 클라이언트로 진행합니다.

### Codex

[HTTP TOML 예시](../examples/codex-http-mcp.toml)로 `~/.codex/config.toml`의 `[mcp_servers.basic-memory]` 표만 교체합니다. 기존 `command`, `args`, stdio 전용 환경 설정이 남아 있지 않도록 확인합니다. 다른 MCP 및 권한 설정은 그대로 둡니다. 새 세션에서 실제 읽기까지 확인합니다.

### Claude Code CLI

`claude mcp list`와 `claude mcp get basic-memory`로 기존 연결의 범위와 설정을 확인합니다. 앱이 관리하는 `~/.claude.json` 전체를 직접 덮어쓰지 않습니다. 설치 버전에서 `claude mcp add --help`, `claude mcp remove --help`의 문법을 확인한 후, 사용자 범위의 기존 항목을 백업하고 등록을 교체합니다.

```sh
claude mcp remove --scope user basic-memory
claude mcp add --transport http --scope user basic-memory http://127.0.0.1:47820/mcp
```

위 명령은 기존 사용자 범위 항목을 교체하는 예시입니다. 프로젝트별 설정이나 관리 정책의 동명 서버가 있으면 먼저 충돌을 확인하세요. 등록 실패 시 이전 설정으로 복구합니다.

### Claude Desktop

로컬 설정의 stdio 방식은 유지하되 Basic Memory 대신 `mcp-proxy`를 실행합니다. 사례에서는 0.15.2를 전용 가상환경에 설치했습니다. 아래 설치 예시는 Python 3.12 기준입니다. Apple Silicon macOS + Python 3.12용 [해시 고정 의존성 목록](../requirements/mcp-proxy-macos-arm64-py312.txt)을 저장소 루트에서 사용합니다. 기존 설치를 덮어쓰지 말고 새 전용 환경을 만드세요. Intel Mac 또는 다른 Python 버전은 별도로 잠금·검증해야 합니다.

```sh
python3.12 -m venv "/ABSOLUTE/PATH/bridge-venv"
"/ABSOLUTE/PATH/bridge-venv/bin/python" -m pip install --require-hashes \
  --only-binary=:all: -r requirements/mcp-proxy-macos-arm64-py312.txt
mkdir -p "/ABSOLUTE/PATH/bridge-home"
chmod 700 "/ABSOLUTE/PATH/bridge-home"
"/ABSOLUTE/PATH/bridge-venv/bin/mcp-proxy" --help
```

[일반 채팅용 JSON 예시](../examples/claude-proxy-mcp.json)의 자리표시자를 바꾸고 `~/Library/Application Support/Claude/claude_desktop_config.json`의 `mcpServers.basic-memory` 객체만 교체합니다. `env -i`와 별도 HOME을 사용하여 불필요한 셸 환경과 다른 계정 설정을 상속하지 않도록 합니다. 이 중계는 수신 포트를 열지 않는 stdio-to-HTTP 모드입니다.

Desktop 일반 채팅과 내장 Code 탭을 각각 시험하세요. Code 탭에서 직접 HTTP 초기화와 중계 호출이 모두 관측될 수 있으므로 소켓 수만으로 중복 도구 호출을 판단하지 않습니다. 시크릿 채팅은 별도 지원 범위를 확인해야 합니다.

### ChatGPT 웹·dots

기존 터널 ID, 인증 파일 참조, 권한, 커넥터와 LaunchAgent는 유지합니다. [터널 HTTP 프로필 예시](../examples/tunnel-http-profile.json)를 참고하여 기존 로컬 프로필의 main 채널 `mcp.commands` 바인딩만 `mcp.server_urls`로 전환하고 `mcp.startup_wait_timeout: 60s`를 설정합니다. 다른 채널은 보존하고 main을 중복 등록하지 않습니다.

`tunnel-client doctor --profile <프로필명>`으로 확인하고, 작업 중인 연결이 끝난 뒤 안전한 재적용 또는 다음 로그인에서 시작 상태·health·ready·poll 및 실제 읽기를 확인합니다. 프로필 검색 경로를 별도로 사용하는 경우 기존 `--profile-dir`도 지정합니다. 60초는 서버의 초기 준비 대기 상한이며 모든 장애의 복구 보장은 아닙니다.

기존 [설정 병합 스크립트](quickstart.md)는 stdio 생성을 위한 것이므로 이 HTTP 구성을 덮어쓰는 데 사용하지 않습니다.

## 4. 검색·회수·보안 확인

- 각 앱의 새 채팅에서 정확한 프로젝트를 지정해 README 읽기, 한국어 키워드와 의미 검색을 각각 시험합니다. 1.1.0에서는 `bm_search`의 `mode=text`와 `mode=semantic`을 명시하고 같은 가상 시험 노트로 비교합니다. 검색 결과가 없을 경우 다른 모드나 제목·경로로 확인합니다.
- 검색 품질을 유지하려면 기존 모델과 차원, 인덱스가 그대로인지 확인합니다. 운영 사례는 로컬 FastEmbed의 `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`(384차원), SQLite FTS5·sqlite-vec를 사용했습니다. 모델과 DB를 변경하라는 설치 조건은 아닙니다.
- 원본 대신 개인 정보가 없는 임시 노트에서 생성·수정·재조회·정리를 검증합니다. 동시 쓰기는 서로 다른 노트로 시험하고 동일 노트 수정 시 최신 체크섬을 사용합니다. 쓰기 응답이 유실되면 무조건 재전송하지 말고 먼저 재조회합니다.
- 여러 채팅·CLI 세션을 열고 자연 종료 후 프로세스를 다시 확인합니다. HTTP 서버는 유지되고 stdio Basic Memory가 추가 생성되지 않는지, 중계가 불필요하게 누적되지 않는지 확인합니다. 실제 로그인 또는 승인된 유지보수 후 같은 검증을 반복합니다.

```sh
ps -axo pid,ppid,lstart,rss,comm | grep -E 'basic-memory|mcp-proxy|tunnel-client'
lsof -nP -iTCP:47820 -sTCP:LISTEN
```

`ps`의 RSS 단위는 KiB입니다. 실행 이름이 Python으로 보일 수도 있어 PID·부모·인수를 로컬에서 구분하고, macOS physical footprint는 동일 기준으로 별도 측정합니다. 환경 변수·전체 명령행·비밀값은 공유하지 않습니다.

HTTP는 **127.0.0.1에만 바인딩**합니다. 1.1.0의 HTTP 서버에는 자체 인바운드 인증이 없으므로 루프백도 신뢰할 수 없는 로컬 프로세스에 대한 인증 경계가 아닙니다. 외부에 신규 포트를 공개하거나 인증을 우회하지 않습니다. 기존 터널의 최소 권한, 비밀 파일 0600 및 상위 디렉터리 0700을 유지합니다. 실제 토큰·개인 노트·백업은 이 저장소에 커밋하지 않습니다.

### 설치 의존성과 권한 추가 점검

- 정책: 개인 단일 사용자·신뢰하는 앱에만 적용합니다. 프로젝트 제한은 OS 접근 제어 또는 사용자별 인증이 아닙니다. 쓰기 권한이 있는 클라이언트는 노트를 수정하거나 삭제할 수 있으므로 신뢰하지 않는 앱·사용자와 서버를 공유하지 않습니다.
- Basic Memory 1.1.0은 루프백 HTTP에서 Host/Origin 검증을 활성화합니다. 운영 전 개인 정보 없는 임시 Vault 두 개로 정상 초기화·읽기, 허용되지 않은 Host/Origin 요청 거절, 다른 프로젝트의 데이터가 반환·변경되지 않는지 확인합니다. 단순 project 인수는 서버 제한으로 고정될 수 있어 명시적 project/path 요청도 함께 확인합니다. 실제 운영 데이터에 삭제·침투 시험을 하지 않습니다. 결과는 정상 허용과 거절을 구분해 기록합니다.
- 공유 서버의 프로젝트 제한과 실제 도구 목록을 대조하고, 프로젝트 삭제가 비활성인지 확인합니다. 읽기 전용 사용이 목표라면 Basic Memory의 read_only 설정을 검토하되 전체 공유 서버에 영향을 주므로 기존 쓰기 기능을 유지해야 할 때는 승인 없이 변경하지 않습니다.
- [터널 권한 안내](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)에 따라 조직·워크스페이스 연결 범위와 런타임 Read/Use 권한, ChatGPT 커넥터의 도구 승인·쓰기/삭제 권한을 각각 확인합니다. 터널 연결 성공이 곧 적절한 권한 설정을 뜻하지 않습니다.
- 비공개 로그 디렉터리는 0700, 기존 로그 파일은 0600으로 확인합니다. LaunchAgent Umask 077은 새 파일의 권한에만 영향을 주므로 기존 파일도 확인합니다. 로그 전문, 요청 본문, 세션 ID, 키는 공개하지 않습니다.
- `vault_doctor.py --config`는 JSON/TOML/plist의 예시 HTTP URL, 중계, 터널 main 채널 및 바인딩을 정적으로 검사합니다. 연결하거나 권한·서버 버전·프로젝트 제한을 실제 검증하지 않습니다. 일반 YAML은 JSON 호환 형식만 지원하며 임의 명령을 실행하지 않습니다.
- 잠금 갱신은 [입력 파일](../requirements/mcp-proxy.in)을 기준으로 별도 검토합니다. 예: `uv pip compile --python-version 3.12 --python-platform aarch64-apple-darwin --generate-hashes --only-binary :all: requirements/mcp-proxy.in -o requirements/mcp-proxy-macos-arm64-py312.txt`. 해시를 검증해 설치하고 `pip check`, `pip-audit -r requirements/mcp-proxy-macos-arm64-py312.txt --require-hashes --disable-pip`를 실행합니다. 취약점 검색은 알려진 공지에 한정되며 설치된 전체 시스템에 대한 안전 보장이 아닙니다.

2026-12-20 격리 Linux/Python 3.12·Basic Memory 1.1.0 검증: 임시 Vault 두 개를 등록하고 서버를 하나로 제한한 결과 정상 읽기 성공, 외부 Host 421·Origin 403, 다른 프로젝트의 한정 경로 읽기·쓰기 오류 및 파일 미생성을 확인했습니다. 단순 project 인수만 다른 경우 제한된 프로젝트 본문이 반환됐으며 다른 프로젝트의 본문은 반환되지 않았습니다. 이는 한 환경의 결과로 macOS 실제 앱·터널·모든 도구에 대한 권한 보장은 아닙니다.

## 운영 측정과 검증 범위

한 macOS 컴퓨터의 운영 표본이며 재현 가능한 CI 벤치마크나 모든 환경의 성능 보장이 아닙니다. Basic Memory 1.1.0, FastMCP 4.2.6, FastEmbed 0.9.1, mcp-proxy 0.15.2, tunnel-client 0.0.15 환경에서 확인했습니다.

| 항목 | 전환 전 (12/12) | 전환 후 (12/19) |
|---|---:|---:|
| Basic Memory HTTP | 1 | 1 |
| Basic Memory stdio | 12 | 0 |
| Desktop 중계 | 0 | 1 |
| 합산 physical footprint (MiB) | 8,170.90 | 966.88 |
| 합산 RSS (MiB) | 607.20 | 183.72 |

터널과 AI 앱 본체는 제외했습니다. 표본 간 재부팅·세션 수·부하가 다르며 footprint 감소는 약 88.2%입니다. RSS와 footprint를 합하거나 이 감소량을 실제 반환 RAM으로 해석하지 않습니다. 별도의 격리 비교에서는 모델을 적재한 stdio 한 개의 footprint가 약 806~807 MiB, 중계 한 개는 약 47~54 MiB였으나 반복 의미 검색 중앙값은 26.75ms에서 168.2ms로 증가했습니다. 절감과 지연 모두 워크로드에 의존합니다.

| 항목 | 운영 확인 범위 |
|---|---|
| Codex·Claude Code CLI·Desktop 일반·내장 Code | 실제 읽기 및 한국어 텍스트·의미 검색 확인 |
| ChatGPT 웹·dots | 읽기와 터널 전달 확인, dots는 사용자 결과와 같은 시간대 수락 로그 대조 |
| 프로세스 수 | 약 10분간 649개 표본에서 HTTP 1·stdio 0·중계 1 관측. 더 짧은 프로세스 및 수일간 누적은 미확인 |
| 자동 시작 | 자연 재부팅 후 서버·터널 시작 및 ready 정상. 60초 대기 설정으로 당시 시작 시 503 해소 |
| 임시 노트 CRUD | 전환 중 Codex/Claude Code 계열 왕복 확인. 최종 구성의 모든 앱 쓰기는 미검증 |
| 동시 접근·회수 | 교차 접근과 일부 시험 세션 회수 확인. 모든 채팅의 실제 병렬 실행과 서버 세션 종료는 미검증 |
| Desktop 시크릿 | 도구 미노출 현상 재현. 내부 원인은 미확정이며 우회하지 않음 |
| 복구 | 네 설정의 백업·권한·체크섬 및 적용 항목 대조. 최종 구성의 강제 장애 복구·전체 실제 원복은 미검증 |

위 수치와 결과는 작성자의 기존 운영 기록을 요약한 것입니다. CI의 stdio 고정 시험 버전·지원 OS는 [기능 상태](status.md)와 같으며, 이번 공개 예시로 신규 설치를 다시 시험한 것은 아닙니다.

## 5. 문제가 생기면 부분 복구하기

1. 전환 당시 백업과 현재 설정의 대상 항목을 비교하고 현재 설정도 새로 백업합니다. 변경 충돌을 발견하면 자동 덮어쓰기 대신 멈춥니다.
2. 문제가 발생한 클라이언트 하나만 원래의 stdio 명령·인수·환경으로 되돌립니다. 터널은 기존 main 바인딩과 준비 대기를 필요한 부분만 복구합니다. 다른 채널·앱 설정과 프로젝트별 권한을 보존합니다.
3. TOML·JSON·YAML 형식과 파일 권한을 확인하고 작업이 끝난 세션에서 새 연결 및 읽기·검색을 시험합니다. 터널은 상태 검사도 확인합니다.
4. 공유 서버를 더 이상 사용하지 않는 것이 확인된 경우에만 별도 유지보수 시간에 자동 실행을 해제합니다. 기존 연결이 남아 있다면 서버를 유지합니다.

연결 실패 때문에 모델을 재다운로드하거나 인덱스를 재생성하거나 Vault·실행 중인 DB를 이전 파일로 덮어쓰지 않습니다. 데이터 복구가 실제로 필요한 경우에는 [별도 복구 절차](maintenance.md)를 따릅니다.

## 참고 문서

- [Basic Memory v1.1.0 MCP 실행 명령](https://github.com/basicmachines-co/basic-memory/blob/v1.1.0/src/basic_memory/cli/commands/mcp.py)
- [Codex MCP 설정](https://developers.openai.com/codex/mcp)
- [Claude Code MCP 설정](https://code.claude.com/docs/en/mcp)
- [mcp-proxy v0.15.2](https://github.com/sparfenyuk/mcp-proxy/tree/v0.15.2)
- [tunnel-client v0.0.15 설정](https://github.com/openai/tunnel-client/blob/v0.0.15/docs/configuration.md)
