#!/usr/bin/env python3
"""설치 전후 사전 검사 (읽기 전용). 표준 라이브러리만 사용 (Python 3.11+).

    python3 scripts/vault_doctor.py --vault /path/to/Vault [--project ai-vault] \
        [--config examples/claude-mcp.json ...] [--config-dir DIR]

--config에는 MCP 설정(JSON/TOML), 터널 프로필(JSON), LaunchAgent plist를 줄 수 있다.
검사만 하고 아무것도 수정·실행하지 않는다 (basic-memory는 --version만 호출).
공유 HTTP/중계 예시는 정적 검사이며 실제 연결·권한을 시험하지 않는다.
키 파일은 존재와 권한만 보고 내용은 읽지 않으며, 비밀값처럼 보이는 문자열은 값 없이 위치·종류만 알린다.
종료 코드: 0 = 오류 없음(경고 가능), 1 = 오류 있음.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 11):
    sys.exit(f"Python 3.11 이상이 필요합니다 (현재 {sys.version.split()[0]}). `python3 --version`으로 확인하고 3.11 이상 인터프리터로 실행하세요.")

import argparse
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

PLACEHOLDERS = ("/ABSOLUTE/PATH", "REPLACE_WITH", "C:\\ABSOLUTE")
# 값은 출력하지 않고 종류와 위치만 보고한다.
SECRET_PATTERNS = {
    "OpenAI/Anthropic 형식 키": re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    "GitHub 토큰": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    "AWS 액세스 키": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "개인 키 블록": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
}
SKIP_DIRS = {".git", ".obsidian", ".basic-memory", "node_modules"}
SCAN_SUFFIXES = {".md", ".json", ".toml", ".yaml", ".yml", ".txt", ".plist"}
MAX_CONTEXT_SCAN = 2000


class Report:
    def __init__(self) -> None:
        self.errors = 0
        self.warnings = 0

    def ok(self, msg: str) -> None:
        print(f"[ OK ] {msg}")

    def warn(self, msg: str) -> None:
        self.warnings += 1
        print(f"[WARN] {msg}")

    def err(self, msg: str) -> None:
        self.errors += 1
        print(f"[FAIL] {msg}")


def check_binary(r: Report, binary: str) -> None:
    exe = shutil.which(binary) or (binary if Path(binary).is_file() else None)
    if not exe:
        r.err(f"'{binary}' 실행 파일을 찾을 수 없음. Basic Memory를 설치하거나 --binary로 절대 경로를 지정")
        return
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        text = (out.stdout or out.stderr).strip().splitlines()
        r.ok(f"{exe}: {text[0] if text else '버전 출력 없음'}")
    except (OSError, subprocess.TimeoutExpired) as e:
        r.err(f"{exe} --version 실행 실패: {type(e).__name__}")


def _front_value(path: Path, key: str) -> str | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text.startswith("---"):
        return None
    m = re.search(rf"^{re.escape(key)}:\s*(\S+)", text.split("\n---", 1)[0], re.M)
    return m.group(1) if m else None


def check_vault(r: Report, vault: Path) -> None:
    if not vault.is_dir():
        r.err(f"Vault 폴더가 없음: {vault}")
        return
    r.ok(f"Vault 폴더 확인: {vault}")
    if (vault / "README.md").is_file():
        r.ok("README.md 있음 (AI가 처음 읽는 운영 규칙)")
    else:
        r.warn("Vault에 README.md가 없음. templates/vault-readme.md를 참고해 만들기")
    md = [p for p in vault.rglob("*.md") if not set(p.relative_to(vault).parts) & SKIP_DIRS]
    r.ok(f"Markdown 노트 {len(md)}개")
    if md and not any(_front_value(p, "context_role") for p in md[:MAX_CONTEXT_SCAN]):
        r.warn("context_role 메타데이터가 있는 노트가 없음. 현재 요약 필터 검색은 결과가 비어 있을 수 있음 (필터 없는 검색으로 대체 가능)")


def scan_secrets(r: Report, vault: Path, extra: list[Path]) -> None:
    hits = 0
    files = [p for p in vault.rglob("*") if p.is_file() and p.suffix in SCAN_SUFFIXES
             and not set(p.relative_to(vault).parts) & SKIP_DIRS] if vault.is_dir() else []
    for p in files + extra:
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for kind, rx in SECRET_PATTERNS.items():
            if rx.search(text):
                hits += 1
                r.warn(f"비밀값처럼 보이는 {kind}: {p} (값은 출력하지 않음). 공개 저장소에 올리기 전에 제거")
    if not hits:
        r.ok("비밀값 패턴 없음 (정규식 기반의 간이 검사이며 완전한 검사가 아님)")


def _exists_unless_placeholder(path_str: str) -> bool:
    return any(p in path_str for p in PLACEHOLDERS) or Path(path_str).is_file() or bool(shutil.which(path_str))


def _project_arg(args: list) -> tuple[bool, str | None]:
    """(--project가 있는지, 그 값). `--project NAME`과 `--project=NAME` 형식을 모두 읽는다."""
    for i, a in enumerate(args):
        if a == "--project":
            return True, (args[i + 1] if i + 1 < len(args) else None)
        if isinstance(a, str) and a.startswith("--project="):
            return True, a.split("=", 1)[1]
    return False, None


def _check_command(r: Report, name: str, cmd: str, args: list, project: str) -> None:
    if not isinstance(cmd, str) or not cmd:
        r.err(f"{name}: command 누락 또는 형식 오류")
    elif not _exists_unless_placeholder(cmd):
        r.err(f"{name}: command 경로가 존재하지 않음: {cmd}")
    found, got = _project_arg(args)
    if not found:
        r.warn(f"{name}: args에 --project가 없음 (기본 프로젝트가 사용됨)")
    elif got != project:
        r.err(f"{name}: --project 값이 '{project}'와 다름: {got!r}")


def _check_parent_dir(r: Report, name: str, label: str, value: object) -> None:
    if isinstance(value, str) and value and not any(p in value for p in PLACEHOLDERS) and not Path(value).parent.is_dir():
        r.warn(f"{name}: {label}의 상위 폴더가 없음 → 실행 전에 만들어 둘 것: {Path(value).parent}")


def _check_http_url(r: Report, name: str, url: object) -> None:
    """공유 HTTP 예시의 로컬 주소만 허용한다. 요청을 보내거나 값을 출력하지 않는다."""
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        valid = (parsed is not None and parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
                 and parsed.port is not None and 0 < parsed.port <= 65535
                 and parsed.path == "/mcp" and parsed.username is None and parsed.password is None
                 and not parsed.query and not parsed.fragment and not any(c.isspace() or ord(c) < 32 for c in url))
    except ValueError:
        valid = False
    if not valid:
        r.err(f"{name}: 공유 HTTP URL은 http://127.0.0.1:<port>/mcp 형식이어야 함 (값은 출력하지 않음)")
    else:
        r.ok(f"{name}: 공유 HTTP 루프백 주소 형식 정상")
        r.warn(f"{name}: 실제 서버의 프로젝트 제한·도구 권한·연결은 별도 검증 필요")


def _check_log_permissions(r: Report, name: str, value: object) -> None:
    if os.name != "posix" or not isinstance(value, str) or any(p in value for p in PLACEHOLDERS):
        return
    path = Path(value)
    if path.exists() and path.stat().st_mode & 0o077:
        r.warn(f"{name}: 기존 로그 파일 권한이 넓음 (0600 권장)")
    if path.parent.is_dir() and path.parent.stat().st_mode & 0o077:
        r.warn(f"{name}: 로그 디렉터리 권한이 넓음 (0700 권장)")


def _check_mcp_servers(r: Report, name: str, data: object, key: str, project: str) -> None:
    servers = data.get(key) if isinstance(data, dict) else None
    server = servers.get("basic-memory") if isinstance(servers, dict) else None
    if not isinstance(server, dict):
        r.err(f"{name}: basic-memory 서버 항목이 없음 (찾은 위치: {key}). 프로젝트별(local) 범위에만 등록됐다면 이 검사는 찾지 못함")
        return
    if "url" in server:
        if "command" in server or "args" in server:
            r.err(f"{name}: HTTP URL과 stdio command/args를 동시에 설정할 수 없음")
        _check_http_url(r, name, server["url"])
        return
    args = server.get("args", [])
    args = args if isinstance(args, list) else []
    cmd = server.get("command", "")
    # 저장소의 env -i 중계 예시만 식별하며 임의 명령은 실행하지 않는다.
    if cmd == "/usr/bin/env" and any(isinstance(a, str) and Path(a).name == "mcp-proxy" for a in args):
        if (len(args) != 7 or args[0] != "-i" or
                not isinstance(args[1], str) or not args[1].startswith("HOME=") or
                args[2:4] != ["PATH=/usr/bin:/bin", "LANG=en_US.UTF-8"] or
                not isinstance(args[4], str) or Path(args[4]).name != "mcp-proxy" or
                args[5] != "--transport=streamablehttp"):
            r.err(f"{name}: 중계 인수는 env -i 및 전용 HOME을 사용하는 예시와 일치해야 함")
            return
        if not Path(args[4]).is_absolute() or not _exists_unless_placeholder(args[4]):
            r.err(f"{name}: 중계 실행 파일의 절대 경로 확인 필요")
        home = Path(args[1][5:])
        if not home.is_absolute() or not home.is_dir():
            r.err(f"{name}: 중계 HOME의 절대 경로 및 디렉터리 확인 필요")
        elif os.name == "posix" and home.stat().st_mode & 0o077:
            r.warn(f"{name}: 중계 HOME 권한이 넓음 (0700 권장)")
        _check_http_url(r, name, args[-1])
        return
    _check_command(r, name, cmd, args, project)


def _check_tunnel(r: Report, name: str, data: dict, project: str) -> None:
    cp = data.get("control_plane") if isinstance(data.get("control_plane"), dict) else {}
    if not cp.get("tunnel_id"):
        r.err(f"{name}: control_plane.tunnel_id 누락")
    key = cp.get("api_key", "")
    if isinstance(key, str) and key.startswith("file:"):
        kp = Path(key[5:])
        if any(p in key for p in PLACEHOLDERS):
            pass  # 자리 표시자는 아래 공통 검사가 보고함
        elif not kp.is_file():
            r.err(f"{name}: api_key 파일이 없음: {kp}")
        elif os.name == "posix" and kp.stat().st_mode & 0o077:
            r.warn(f"{name}: 키 파일 권한이 넓음(소유자만 읽기·쓰기 0600 권장): {kp}")
    elif key:
        r.warn(f"{name}: api_key가 file: 참조가 아님. 키 값이 설정 파일에 직접 들어 있다면 공개 저장소에 올리지 말 것(값은 출력하지 않음)")
    else:
        r.err(f"{name}: control_plane.api_key 누락")
    mcp = data.get("mcp") if isinstance(data.get("mcp"), dict) else {}
    channels = set()
    for field in ("commands", "server_urls"):
        entries = mcp.get(field, [])
        if not isinstance(entries, list):
            r.err(f"{name}: mcp.{field}는 목록이어야 함")
            continue
        for entry in entries:
            channel = entry.get("channel") if isinstance(entry, dict) else None
            if not isinstance(channel, str) or not channel:
                r.err(f"{name}: mcp.{field} 채널 누락")
                continue
            if channel in channels:
                r.err(f"{name}: MCP 채널 중복")
            channels.add(channel)
            if field == "server_urls":
                if channel == "main":
                    _check_http_url(r, name, entry.get("url"))
                else:
                    r.warn(f"{name}: main 이외의 HTTP 채널은 별도 검증 필요")
            else:
                line = entry.get("command", "")
                try:
                    parts = shlex.split(line, posix=(os.name != "nt")) if isinstance(line, str) else []
                except ValueError:
                    r.err(f"{name}: MCP command 구문 오류 (값은 출력하지 않음)")
                    continue
                parts = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] == '"' else p for p in parts]
                _check_command(r, name, parts[0] if parts else "", parts[1:], project)
    if "main" not in channels:
        r.err(f"{name}: MCP main 채널 누락 (commands 또는 server_urls)")
    log = data.get("log") if isinstance(data.get("log"), dict) else {}
    health = data.get("health") if isinstance(data.get("health"), dict) else {}
    _check_parent_dir(r, name, "log.file", log.get("file"))
    _check_log_permissions(r, name, log.get("file"))
    _check_parent_dir(r, name, "health.url_file", health.get("url_file"))


def _check_plist(r: Report, name: str, data: dict, project: str) -> None:
    prog = data.get("ProgramArguments") or []
    if not prog:
        r.err(f"{name}: ProgramArguments 누락")
    elif not _exists_unless_placeholder(str(prog[0])):
        r.err(f"{name}: 실행 파일이 존재하지 않음: {prog[0]}")
    if isinstance(prog, list) and "streamable-http" in prog:
        if "--host" not in prog or prog[prog.index("--host") + 1:prog.index("--host") + 2] != ["127.0.0.1"]:
            r.err(f"{name}: HTTP LaunchAgent는 127.0.0.1에만 바인딩해야 함")
        found, selected = _project_arg(prog)
        if not found or selected != project:
            r.err(f"{name}: HTTP LaunchAgent의 --project 대상 불일치 또는 누락")
        if data.get("Umask") != 63:
            r.warn(f"{name}: HTTP LaunchAgent Umask 077(정수 63) 권장")
    wd = data.get("WorkingDirectory")
    if isinstance(wd, str) and not any(p in wd for p in PLACEHOLDERS) and not Path(wd).is_dir():
        r.err(f"{name}: WorkingDirectory가 존재하지 않음: {wd}")
    for k in ("StandardOutPath", "StandardErrorPath"):
        _check_parent_dir(r, name, k, data.get(k))
        _check_log_permissions(r, name, data.get(k))


def check_config(r: Report, path: Path, project: str) -> None:
    if not path.is_file():
        r.err(f"설정 파일이 없음: {path}")
        return
    name = path.name
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    left = [p for p in PLACEHOLDERS if p in text]
    try:
        if path.suffix == ".plist":
            data, kind = plistlib.loads(raw), "plist"
        elif path.suffix == ".toml":
            data, kind = tomllib.loads(raw.decode("utf-8-sig")), "mcp-toml"
        else:
            data = json.loads(raw.decode("utf-8-sig"))
            kind = "tunnel" if isinstance(data, dict) and "control_plane" in data else "mcp-json"
    except Exception as e:  # noqa: BLE001 - 형식별로 예외 종류가 달라 한 곳에서 사용자 메시지로 바꾼다
        hint = " (YAML은 JSON과 호환되는 형식일 때만 검사할 수 있음)" if path.suffix in {".yaml", ".yml"} else ""
        r.err(f"{name}: 문법 오류 ({type(e).__name__}){hint}")
        return
    r.ok(f"{name}: 문법 정상 ({kind})")
    if left:
        r.err(f"{name}: 자리 표시자가 남아 있음 {left} → 실제 값으로 교체 필요")
    if kind == "mcp-toml":
        _check_mcp_servers(r, name, data, "mcp_servers", project)
    elif kind == "mcp-json":
        _check_mcp_servers(r, name, data, "mcpServers", project)
    elif kind == "tunnel":
        _check_tunnel(r, name, data, project)
    else:
        _check_plist(r, name, data if isinstance(data, dict) else {}, project)


def bm_data_dir(config_dir: str | None) -> Path:
    """Basic Memory(0.22.1 resolve_data_dir)와 같은 우선순위로 설정 폴더를 정한다.
    --config-dir > BASIC_MEMORY_CONFIG_DIR > $XDG_CONFIG_HOME/basic-memory > ~/.basic-memory"""
    if config_dir:
        return Path(config_dir)
    if explicit := os.environ.get("BASIC_MEMORY_CONFIG_DIR"):
        return Path(explicit)
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        return Path(xdg) / "basic-memory"
    return Path.home() / ".basic-memory"


def check_registered(r: Report, project: str, vault: Path, config_dir: str | None) -> None:
    """프로젝트 등록 여부를 Basic Memory의 config.json에서 읽기 전용으로 확인한다."""
    cfg = bm_data_dir(config_dir) / "config.json"
    if not cfg.is_file():
        r.warn(f"Basic Memory 설정을 찾을 수 없음({cfg}). 아직 project add 전이면 정상. 다른 위치를 쓴다면 --config-dir로 지정")
        return
    try:
        projects = json.loads(cfg.read_text(encoding="utf-8")).get("projects", {})
    except ValueError:
        r.err(f"{cfg}: JSON을 읽을 수 없음")
        return
    entry = projects.get(project)
    if entry is None:
        r.err(f"프로젝트 ID '{project}'가 Basic Memory에 등록되지 않음. 등록된 ID: {sorted(projects)}")
    elif Path(entry.get("path", "")).resolve() != vault.resolve():
        r.err(f"프로젝트 '{project}'가 다른 폴더를 가리킴: {entry.get('path')} ≠ {vault}")
    else:
        r.ok(f"프로젝트 '{project}' → Vault 폴더 일치")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # 비 UTF-8 콘솔에서도 한글 출력이 깨지지 않게 (Windows는 미검증)
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vault", required=True, type=Path, help="Vault(Markdown 폴더) 경로")
    ap.add_argument("--project", default="ai-vault", help="Basic Memory 프로젝트 ID (기본: ai-vault)")
    ap.add_argument("--binary", default="basic-memory", help="basic-memory 실행 파일 이름 또는 경로")
    ap.add_argument("--config", action="append", default=[], type=Path, help="검사할 설정 파일(MCP JSON/TOML, 터널 프로필, plist), 여러 번 지정 가능")
    ap.add_argument("--config-dir", help="Basic Memory 설정 폴더 (기본: BASIC_MEMORY_CONFIG_DIR, 없으면 $XDG_CONFIG_HOME/basic-memory, 없으면 ~/.basic-memory)")
    a = ap.parse_args(argv)
    r = Report()
    check_binary(r, a.binary)
    check_vault(r, a.vault)
    check_registered(r, a.project, a.vault, a.config_dir)
    for c in a.config:
        check_config(r, c, a.project)
    scan_secrets(r, a.vault, a.config)
    print(f"\n오류 {r.errors}건, 경고 {r.warnings}건. 이 검사는 설정·파일 상태만 보며 MCP 호출이나 채팅에서의 AI 동작은 검증하지 않음")
    return 1 if r.errors else 0


if __name__ == "__main__":
    sys.exit(main())
