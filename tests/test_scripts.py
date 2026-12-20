"""표준 라이브러리 unittest. 실행: python3 -m unittest discover -s tests -v   (Python 3.11+)

basic-memory를 실행하지 않는 단위 테스트만 포함한다. run_doctor는 --binary를 항상 FAKE_BIN으로 지정해
PATH에 설치된 실제 basic-memory를 호출하지 않는다 (실제 호출 시험은 scripts/demo_roundtrip.py, scripts/mcp_stdio_check.py).
"""
import contextlib
import io
import json
import os
import plistlib
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import demo_roundtrip as dr  # noqa: E402
import mcp_stdio_check as mcs  # noqa: E402
import merge_mcp_config as mc  # noqa: E402
import vault_doctor as vd  # noqa: E402

FAKE_BIN = sys.executable  # 모든 OS에 존재하는 절대 경로 실행 파일


def run_doctor(*args):
    args = list(args)
    if "--binary" not in args:
        args += ["--binary", FAKE_BIN]  # 설치된 실제 basic-memory를 실행하지 않는다
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = vd.main(args)
    return code, out.getvalue()


def tmpdir():
    d = tempfile.TemporaryDirectory()
    return d, Path(d.name)


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self._d, self.tmp = tmpdir()
        self.addCleanup(self._d.cleanup)
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        (self.vault / "README.md").write_text("# r\n", encoding="utf-8")
        self.cfgdir = self.tmp / "bm"
        self.cfgdir.mkdir()
        self.register("ai-vault", self.vault)

    def register(self, name, path):
        (self.cfgdir / "config.json").write_text(json.dumps({"projects": {name: {"path": str(path)}}}), encoding="utf-8")

    def doctor(self, *configs, binary=FAKE_BIN):
        args = ["--vault", str(self.vault), "--config-dir", str(self.cfgdir), "--binary", binary]
        for c in configs:
            args += ["--config", str(c)]
        return run_doctor(*args)

    def write_json(self, name, data):
        p = self.tmp / name
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def good_server(self, project="ai-vault"):
        return {"mcpServers": {"basic-memory": {"command": FAKE_BIN, "args": ["mcp", "--project", project]}}}

    def test_every_example_file_flags_placeholders(self):
        configs = [ROOT / "examples" / n for n in ("claude-mcp.json", "codex-mcp.toml", "tunnel-profile.json", "com.example.ai-vault-tunnel.plist")]
        code, out = run_doctor("--vault", str(self.vault), "--config-dir", str(self.cfgdir), *[x for c in configs for x in ("--config", str(c))])
        self.assertEqual(code, 1)
        self.assertEqual(out.count("자리 표시자가 남아 있음"), 4, out)

    def test_project_mismatch_and_missing_vault(self):
        self.register("ai-vault", self.tmp / "elsewhere")
        code, out = self.doctor()
        self.assertEqual(code, 1)
        self.assertIn("다른 폴더", out)
        code, out = run_doctor("--vault", str(self.tmp / "nope"), "--config-dir", str(self.cfgdir))
        self.assertIn("Vault 폴더가 없음", out)

    def test_clean_setup_passes(self):
        good = self.write_json("ok.json", self.good_server())
        code, out = self.doctor(good)
        self.assertEqual(code, 0, out)

    def test_wrong_project_arg_detected(self):
        bad = self.write_json("bad.json", self.good_server("other"))
        code, out = self.doctor(bad)
        self.assertEqual(code, 1)
        self.assertIn("--project 값이", out)

    def test_weird_json_shapes_do_not_crash(self):
        for name, data in {"list.json": [], "null.json": {"mcpServers": None}, "str.json": {"mcpServers": {"basic-memory": "x"}}}.items():
            code, out = self.doctor(self.write_json(name, data))
            self.assertEqual(code, 1, name)
            self.assertIn("basic-memory 서버 항목이 없음", out, name)

    def test_secret_scan_reports_location_not_value(self):
        secret = "sk-" + "a1B2c3D4" * 4
        (self.vault / "note.md").write_text(f"key: {secret}\n", encoding="utf-8")
        _, out = self.doctor()
        self.assertIn("note.md", out)
        self.assertNotIn(secret, out)

    def test_broken_json_config(self):
        broken = self.tmp / "b.json"
        broken.write_text("{bad", encoding="utf-8")
        code, out = self.doctor(broken)
        self.assertEqual(code, 1)
        self.assertIn("문법 오류", out)

    # --- 터널 프로필 / plist ---
    def tunnel_profile(self, **over):
        key = self.tmp / "runtime-api-key"
        key.write_text("dummy-not-a-secret", encoding="utf-8")
        os.chmod(key, 0o600)
        prof = {
            "control_plane": {"api_key": f"file:{key}", "base_url": "https://example.invalid", "tunnel_id": "abc123"},
            "health": {"url_file": str(self.tmp / "logs" / "h.url")},
            "log": {"file": str(self.tmp / "logs" / "t.log")},
            "mcp": {"commands": [{"channel": "main", "command": f'"{FAKE_BIN}" mcp --project ai-vault'}]},
        }
        (self.tmp / "logs").mkdir(exist_ok=True)
        prof.update(over)
        return self.write_json("profile.json", prof)

    def test_shared_http_codex_accepts_local_url_and_rejects_unsafe_urls(self):
        good = "http://127.0.0.1:47820/mcp"
        p = self.tmp / "codex.toml"
        for url in (good, "http://0.0.0.0:47820/mcp", "http://example.invalid:47820/mcp",
                    "http://127.0.0.1:47820/mcp?token=synthetic", "http://127.0.0.1:99999/mcp",
                    "http://@127.0.0.1:47820/mcp"):
            p.write_text('[mcp_servers.basic-memory]\nurl = ' + json.dumps(url), encoding="utf-8")
            code, out = self.doctor(p)
            self.assertEqual(code, int(url != good), out)
            self.assertNotIn("synthetic", out)
        p.write_text('[mcp_servers.basic-memory]\nurl = "' + good + '"\ncommand = "fake"', encoding="utf-8")
        self.assertEqual(self.doctor(p)[0], 1)

    def test_shared_http_tunnel_accepts_main_and_rejects_duplicate(self):
        binding = {"channel": "main", "url": "http://127.0.0.1:47820/mcp"}
        data = {"server_urls": [binding], "startup_wait_timeout": "60s"}
        code, out = self.doctor(self.tunnel_profile(mcp=data))
        self.assertEqual(code, 0, out)
        data["commands"] = [{"channel": "main", "command": f'"{FAKE_BIN}" mcp --project ai-vault'}]
        self.assertEqual(self.doctor(self.tunnel_profile(mcp=data))[0], 1)
        self.assertEqual(self.doctor(self.tunnel_profile(mcp={"server_urls": []}))[0], 1)

    @unittest.skipUnless(os.name == "posix", "macOS 중계 경로 예시")
    def test_shared_http_bridge_checks_isolated_home_and_url_without_running_it(self):
        home = self.tmp / "bridge-home"
        home.mkdir()
        home.chmod(0o700)
        proxy = self.tmp / "mcp-proxy"
        proxy.touch()
        args = ["-i", f"HOME={home}", "PATH=/usr/bin:/bin", "LANG=en_US.UTF-8",
                str(proxy), "--transport=streamablehttp", "http://127.0.0.1:47820/mcp"]
        data = {"mcpServers": {"basic-memory": {"command": "/usr/bin/env", "args": args}}}
        code, out = self.doctor(self.write_json("bridge.json", data))
        self.assertEqual(code, 0, out)
        args[0] = "-v"
        self.assertEqual(self.doctor(self.write_json("bridge.json", data))[0], 1)

    @unittest.skipUnless(os.name == "posix", "POSIX 권한 검사")
    def test_existing_log_permissions_warn(self):
        folder = self.tmp / "log-dir"
        folder.mkdir()
        folder.chmod(0o755)
        log = folder / "output.log"
        log.touch()
        log.chmod(0o644)
        p = self.tmp / "logs.plist"
        p.write_bytes(plistlib.dumps({"ProgramArguments": [FAKE_BIN], "StandardOutPath": str(log)}))
        code, out = self.doctor(p)
        self.assertEqual(code, 0, out)
        self.assertIn("로그 파일 권한이 넓음", out)
        self.assertIn("로그 디렉터리 권한이 넓음", out)

    def test_shared_http_launchagent_checks_bind_and_project(self):
        p = self.tmp / "http.plist"
        args = [FAKE_BIN, "mcp", "--transport", "streamable-http", "--host", "127.0.0.1",
                "--port", "47820", "--project", "ai-vault"]
        data = {"ProgramArguments": args, "Umask": 63}
        p.write_bytes(plistlib.dumps(data))
        self.assertEqual(self.doctor(p)[0], 0)
        args[5] = "0.0.0.0"
        args[-1] = "other"
        p.write_bytes(plistlib.dumps(data))
        code, out = self.doctor(p)
        self.assertEqual(code, 1, out)
        self.assertIn("127.0.0.1", out)
        self.assertIn("--project 대상 불일치", out)

    def test_tunnel_profile_ok(self):
        code, out = self.doctor(self.tunnel_profile())
        self.assertEqual(code, 0, out)
        self.assertIn("(tunnel)", out)

    def test_tunnel_profile_problems(self):
        p = self.tunnel_profile()
        data = json.loads(p.read_text(encoding="utf-8"))
        data["control_plane"]["tunnel_id"] = ""
        data["control_plane"]["api_key"] = f"file:{self.tmp / 'missing-key'}"
        data["mcp"]["commands"][0]["command"] = f'"{FAKE_BIN}" mcp --project wrong'
        data["log"]["file"] = str(self.tmp / "no-such-dir" / "t.log")
        code, out = self.doctor(self.write_json("p2.json", data))
        self.assertEqual(code, 1)
        for needle in ("tunnel_id 누락", "api_key 파일이 없음", "--project 값이", "상위 폴더가 없음"):
            self.assertIn(needle, out)

    @unittest.skipUnless(os.name == "posix", "POSIX 권한 검사")
    def test_tunnel_key_permissions_warn_without_reading_key(self):
        p = self.tunnel_profile()
        key = Path(json.loads(p.read_text(encoding="utf-8"))["control_plane"]["api_key"][5:])
        os.chmod(key, 0o644)
        _, out = self.doctor(p)
        self.assertIn("권한이 넓음", out)
        self.assertNotIn("dummy-not-a-secret", out)

    def test_inline_api_key_warns_and_is_not_printed(self):
        p = self.tunnel_profile()
        data = json.loads(p.read_text(encoding="utf-8"))
        data["control_plane"]["api_key"] = "inline-dummy-value-123"
        _, out = self.doctor(self.write_json("p3.json", data))
        self.assertIn("file: 참조가 아님", out)
        self.assertNotIn("inline-dummy-value-123", out)

    def test_project_equals_form_is_understood(self):
        ok = self.write_json("eq-ok.json", {"mcpServers": {"basic-memory": {"command": FAKE_BIN, "args": ["mcp", "--project=ai-vault"]}}})
        self.assertEqual(self.doctor(ok)[0], 0)
        bad = self.write_json("eq-bad.json", {"mcpServers": {"basic-memory": {"command": FAKE_BIN, "args": ["mcp", "--project=other"]}}})
        code, out = self.doctor(bad)
        self.assertEqual(code, 1)
        self.assertIn("--project 값이", out)

    def test_quoted_tunnel_command_with_spaces(self):
        folder = self.tmp / "My Tools"
        folder.mkdir()
        exe = folder / "basic-memory"
        exe.write_text("", encoding="utf-8")
        profile = self.tunnel_profile(mcp={"commands": [{"channel": "main", "command": f'"{exe}" mcp --project ai-vault'}]})
        code, out = self.doctor(profile)
        self.assertEqual(code, 0, out)

    def test_config_dir_resolution_matches_basic_memory(self):
        with mock.patch.dict(os.environ, {}):
            os.environ.pop("BASIC_MEMORY_CONFIG_DIR", None)
            os.environ.pop("XDG_CONFIG_HOME", None)
            self.assertEqual(vd.bm_data_dir(None), Path.home() / ".basic-memory")
            os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "xdg")
            self.assertEqual(vd.bm_data_dir(None), self.tmp / "xdg" / "basic-memory")
            os.environ["BASIC_MEMORY_CONFIG_DIR"] = str(self.tmp / "explicit")
            self.assertEqual(vd.bm_data_dir(None), self.tmp / "explicit")
            self.assertEqual(vd.bm_data_dir(str(self.tmp / "cli")), self.tmp / "cli")

    def test_registered_project_is_found_under_xdg_config_home(self):
        xdg_cfg = self.tmp / "xdg" / "basic-memory"
        xdg_cfg.mkdir(parents=True)
        (xdg_cfg / "config.json").write_text(json.dumps({"projects": {"ai-vault": {"path": str(self.vault)}}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmp / "xdg")}):
            os.environ.pop("BASIC_MEMORY_CONFIG_DIR", None)
            code, out = run_doctor("--vault", str(self.vault))
        self.assertIn("Vault 폴더 일치", out)
        self.assertNotIn("설정을 찾을 수 없음", out)

    @unittest.skipUnless(os.name == "posix", "POSIX 셸 스크립트")
    def test_helper_never_runs_the_real_basic_memory(self):
        log = self.tmp / "calls.log"
        fake_dir = self.tmp / "fakebin"
        fake_dir.mkdir()
        fake = fake_dir / "basic-memory"
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n', encoding="utf-8")
        os.chmod(fake, 0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{fake_dir}{os.pathsep}{os.environ.get('PATH', '')}"}):
            run_doctor("--vault", str(self.vault), "--config-dir", str(self.cfgdir))
        self.assertFalse(log.exists(), "테스트가 PATH의 basic-memory를 실행함")

    def test_plist_checks(self):
        good = self.tmp / "a.plist"
        good.write_bytes(plistlib.dumps({"Label": "x", "ProgramArguments": [FAKE_BIN, "run"], "WorkingDirectory": str(self.tmp)}))
        self.assertEqual(self.doctor(good)[0], 0)
        bad = self.tmp / "b.plist"
        bad.write_bytes(plistlib.dumps({"Label": "x", "ProgramArguments": [str(self.tmp / "nope")], "WorkingDirectory": str(self.tmp / "nodir")}))
        code, out = self.doctor(bad)
        self.assertEqual(code, 1)
        self.assertIn("실행 파일이 존재하지 않음", out)
        self.assertIn("WorkingDirectory가 존재하지 않음", out)


class MergeTests(unittest.TestCase):
    def setUp(self):
        self._d, self.tmp = tmpdir()
        self.addCleanup(self._d.cleanup)

    def run_merge(self, fmt, target, *extra, project="ai-vault"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mc.main(["--format", fmt, "--target", str(target), "--command", FAKE_BIN, "--project", project, *extra])
        return code, out.getvalue()

    def backups(self, name):
        return sorted(self.tmp.glob(f"{name}.bak-*"))

    def test_dry_run_does_not_write(self):
        t = self.tmp / "c.json"
        t.write_text('{"mcpServers": {"x": {"command": "y"}}}', encoding="utf-8")
        before = t.read_text(encoding="utf-8")
        self.run_merge("claude-json", t)
        self.assertEqual(t.read_text(encoding="utf-8"), before)
        self.assertEqual(self.backups("c.json"), [])

    def test_json_apply_preserves_other_keys_makes_backup_and_is_idempotent(self):
        t = self.tmp / "c.json"
        t.write_text('{"theme": "dark", "mcpServers": {"x": {"command": "y"}}}', encoding="utf-8")
        self.run_merge("claude-json", t, "--apply")
        data = json.loads(t.read_text(encoding="utf-8"))
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["mcpServers"]["x"], {"command": "y"})
        self.assertEqual(data["mcpServers"]["basic-memory"]["args"], ["mcp", "--project", "ai-vault"])
        self.assertEqual(len(self.backups("c.json")), 1)
        snapshot = t.read_text(encoding="utf-8")
        _, out = self.run_merge("claude-json", t, "--apply")
        self.assertIn("변경 없음", out)
        self.assertEqual(t.read_text(encoding="utf-8"), snapshot)
        self.assertEqual(len(self.backups("c.json")), 1)  # 재실행은 백업도 만들지 않음

    def test_restore_from_backup_is_byte_identical(self):
        t = self.tmp / "c.toml"
        original = '# 내 설정\nmodel = "x"\n[a]\nb = 1\n'.encode("utf-8")
        t.write_bytes(original)
        self.run_merge("codex-toml", t, "--apply")
        self.assertNotEqual(t.read_bytes(), original)
        t.write_bytes(self.backups("c.toml")[0].read_bytes())  # 문서의 복구 절차: 백업을 원래 이름으로 복사
        self.assertEqual(t.read_bytes(), original)

    def test_json_conflict_requires_replace(self):
        t = self.tmp / "c.json"
        t.write_text('{"mcpServers": {"basic-memory": {"command": "/old"}}}', encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.run_merge("claude-json", t, "--apply")
        self.assertIn("/old", t.read_text(encoding="utf-8"))
        self.run_merge("claude-json", t, "--apply", "--replace")
        self.assertEqual(json.loads(t.read_text(encoding="utf-8"))["mcpServers"]["basic-memory"]["command"], FAKE_BIN)

    def test_unparseable_or_odd_files_are_left_untouched_without_traceback(self):
        cases = {"broken.json": ("claude-json", "{bad"), "list.json": ("claude-json", "[]"),
                 "null.json": ("claude-json", '{"mcpServers": null}'), "inline.toml": ("codex-toml", 'mcp_servers = { other = { command = "x" } }\n')}
        for name, (fmt, content) in cases.items():
            t = self.tmp / name
            t.write_text(content, encoding="utf-8")
            with self.assertRaises(SystemExit) as cm:
                self.run_merge(fmt, t, "--apply")
            self.assertIn("중단", str(cm.exception), name)
            self.assertEqual(t.read_text(encoding="utf-8"), content, name)
            self.assertEqual(self.backups(name), [], name)
            self.assertEqual([p.name for p in self.tmp.glob(f"{name}.*.tmp")], [], name)  # 임시 파일 정리

    def test_toml_appends_keeps_comments_and_is_idempotent(self):
        t = self.tmp / "c.toml"
        t.write_text('# 내 설정\nmodel = "x"\n', encoding="utf-8")
        self.run_merge("codex-toml", t, "--apply")
        text = t.read_text(encoding="utf-8")
        self.assertTrue(text.startswith('# 내 설정\nmodel = "x"\n'))
        entry = tomllib.loads(text)["mcp_servers"]["basic-memory"]
        self.assertEqual(entry["args"], ["mcp", "--project", "ai-vault"])
        _, out = self.run_merge("codex-toml", t, "--apply")
        self.assertIn("변경 없음", out)
        self.assertEqual(t.read_text(encoding="utf-8"), text)

    def test_toml_windows_style_path_is_valid_toml(self):
        block = mc.toml_block(mc.desired(r"C:\Users\me\bin\basic-memory.exe", "ai-vault", "codex-toml"))
        self.assertEqual(tomllib.loads(block)["mcp_servers"]["basic-memory"]["command"], r"C:\Users\me\bin\basic-memory.exe")

    def test_new_file_and_relative_command_rejected(self):
        t = self.tmp / "new" / "c.toml"
        self.run_merge("codex-toml", t, "--apply")
        self.assertTrue(t.exists())
        with self.assertRaises(SystemExit):
            mc.main(["--format", "codex-toml", "--target", str(t), "--command", "basic-memory"])

    def test_claude_json_state_file_refuses_apply_but_allows_preview(self):
        t = self.tmp / ".claude.json"
        t.write_text("{}", encoding="utf-8")
        with self.assertRaises(SystemExit) as cm:
            self.run_merge("claude-json", t, "--apply")
        self.assertIn("claude mcp add", str(cm.exception))
        self.assertEqual(t.read_text(encoding="utf-8"), "{}")
        code, out = self.run_merge("claude-json", t)  # 미리보기는 허용
        self.assertEqual(code, 0)
        self.assertIn("claude mcp add", out)

    def test_conflict_message_hides_env_and_other_values(self):
        t = self.tmp / "c.json"
        entry = {"command": "/old", "args": ["mcp"], "env": {"TOKEN": "SECRET-VALUE-123"}, "headers": {"A": "ZZZ-SECRET"}}
        t.write_text(json.dumps({"mcpServers": {"basic-memory": entry}}), encoding="utf-8")
        with self.assertRaises(SystemExit) as cm:
            self.run_merge("claude-json", t, "--apply")
        msg = str(cm.exception)
        for secret in ("SECRET-VALUE-123", "ZZZ-SECRET"):
            self.assertNotIn(secret, msg)
        self.assertIn("/old", msg)
        self.assertIn("env", msg)  # 키 이름은 알려 준다

    def test_non_utf8_file_aborts_cleanly(self):
        t = self.tmp / "cp949.toml"
        raw = '# 내 설정\nmodel = "x"\n'.encode("cp949")
        t.write_bytes(raw)
        with self.assertRaises(SystemExit) as cm:
            self.run_merge("codex-toml", t, "--apply")
        self.assertIn("UTF-8", str(cm.exception))
        self.assertEqual(t.read_bytes(), raw)
        self.assertEqual(self.backups("cp949.toml"), [])

    def test_suggested_claude_command_quotes_paths_with_spaces(self):
        t = self.tmp / ".claude.json"
        t.write_text("{}", encoding="utf-8")
        spaced = str(self.tmp / "My Tools" / "basic-memory")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            mc.main(["--format", "claude-json", "--target", str(t), "--command", spaced, "--allow-missing-command"])
        self.assertNotEqual(mc.quote_for_shell(spaced), spaced)  # 공백 경로에는 따옴표가 붙는다
        self.assertIn(mc.quote_for_shell(spaced), out.getvalue())

    def test_state_file_guard_ignores_case(self):
        t = self.tmp / ".CLAUDE.JSON"
        t.write_text("{}", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.run_merge("claude-json", t, "--apply")
        self.assertEqual(t.read_text(encoding="utf-8"), "{}")

    @unittest.skipUnless(os.name == "posix", "심볼릭 링크")
    def test_state_file_guard_follows_symlinks(self):
        real = self.tmp / ".claude.json"
        real.write_text("{}", encoding="utf-8")
        link = self.tmp / "settings.json"
        link.symlink_to(real)
        with self.assertRaises(SystemExit):
            self.run_merge("claude-json", link, "--apply")
        self.assertEqual(real.read_text(encoding="utf-8"), "{}")

    def test_atomic_write_refuses_when_file_changed_after_it_was_read(self):
        t = self.tmp / "c.toml"
        t.write_bytes(b"changed by the app\n")
        with self.assertRaises(mc.ChangedUnderUs):
            mc.atomic_write(t, "new\n", expect_old=b"what we read\n")
        self.assertEqual(t.read_bytes(), b"changed by the app\n")
        appeared = self.tmp / "n.toml"
        appeared.write_bytes(b"appeared meanwhile")
        with self.assertRaises(mc.ChangedUnderUs):
            mc.atomic_write(appeared, "new\n", expect_old=None)
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])  # 임시 파일 정리

    def test_main_aborts_cleanly_when_file_changes_during_merge(self):
        t = self.tmp / "c.toml"
        t.write_text('model = "x"\n', encoding="utf-8")
        with mock.patch.object(mc, "atomic_write", side_effect=mc.ChangedUnderUs):
            with self.assertRaises(SystemExit) as cm:
                self.run_merge("codex-toml", t, "--apply")
        self.assertIn("바뀜", str(cm.exception))
        self.assertEqual(t.read_text(encoding="utf-8"), 'model = "x"\n')

    def test_unique_backup_names(self):
        t = self.tmp / "x.json"
        t.write_text("{}", encoding="utf-8")
        first = mc.unique_backup(t)
        first.write_text("", encoding="utf-8")
        self.assertNotEqual(mc.unique_backup(t), first)

    @unittest.skipUnless(os.name == "posix", "POSIX 권한·심볼릭 링크")
    def test_symlink_is_preserved_and_mode_kept(self):
        real = self.tmp / "dotfiles" / "config.toml"
        real.parent.mkdir()
        real.write_text('model = "x"\n', encoding="utf-8")
        os.chmod(real, 0o600)
        link = self.tmp / "config.toml"
        link.symlink_to(real)
        self.run_merge("codex-toml", link, "--apply")
        self.assertTrue(link.is_symlink())
        self.assertIn("basic-memory", real.read_text(encoding="utf-8"))
        self.assertEqual(real.stat().st_mode & 0o777, 0o600)

    def test_crlf_and_bom_inputs(self):
        t = self.tmp / "crlf.toml"
        t.write_bytes(b'model = "x"\r\nname = "y"\r\n')
        self.run_merge("codex-toml", t, "--apply")
        raw = t.read_bytes()
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))  # 모든 줄바꿈이 CRLF 유지
        self.assertEqual(tomllib.loads(raw.decode())["name"], "y")
        j = self.tmp / "bom.json"
        j.write_bytes(b"\xef\xbb\xbf" + b'{"theme": "dark"}')
        self.run_merge("claude-json", j, "--apply")
        self.assertEqual(json.loads(j.read_text(encoding="utf-8-sig"))["theme"], "dark")


class VersionDriftTests(unittest.TestCase):
    """Basic Memory·mcp SDK 버전에 따라 달라지는 출력·필드를 판정 로직이 견디는지 (실제 출력 형태를 요약한 표본)."""

    OK = "done Full-text search index rebuilt\ndone Embeddings complete: 5 entities embedded, 0 skipped, 0 errors\nReindex complete!"
    OFFLINE_0_22 = "done Full-text search index rebuilt\ndone Embeddings complete: 0 entities embedded, 0 skipped, 5 errors\nReindex complete!"
    OFFLINE_0_23 = ("done Full-text search index rebuilt\ndone Embeddings complete (index=sqlite-vec): 0 entities embedded, 0\nskipped, 5 errors\n"
                    "Representative error: Could not load model\nReindex failed: all vector embedding attempts failed.")

    def test_reindex_outcome_across_versions(self):
        self.assertEqual(dr.reindex_outcome(0, self.OK), (True, "텍스트·임베딩 색인 완료"))
        ok, detail = dr.reindex_outcome(0, self.OFFLINE_0_22)   # 0.22.1: 오프라인에서도 종료 코드 0
        self.assertTrue(ok)
        self.assertIn("임베딩 실패", detail)
        ok, detail = dr.reindex_outcome(1, self.OFFLINE_0_23)   # 0.23.x: 종료 코드 1이지만 텍스트 색인은 완료
        self.assertTrue(ok)
        self.assertIn("종료 코드 1", detail)

    def test_reindex_outcome_still_fails_when_text_index_is_missing(self):
        self.assertFalse(dr.reindex_outcome(1, "Traceback ...")[0])
        self.assertFalse(dr.reindex_outcome(1, "Reindex failed: all vector embedding attempts failed.")[0])

    def test_error_flag_handles_both_sdk_field_names(self):
        from types import SimpleNamespace
        self.assertTrue(mcs.error_flag(SimpleNamespace(isError=True)))
        self.assertTrue(mcs.error_flag(SimpleNamespace(is_error=True)))
        self.assertFalse(mcs.error_flag(SimpleNamespace(is_error=False)))
        self.assertFalse(mcs.error_flag(SimpleNamespace()))

    def test_1점0_CLI는_필터와_JSON_출력을_명시한다(self):
        args = dr.tool_args("search-notes", ("한글", "--meta", "context_role=current"), True, "text")
        self.assertEqual(args[0:2], ["search", "한글"])
        self.assertEqual(json.loads(args[args.index("--filters") + 1]), {"context_role": "current"})
        self.assertEqual(args[-3:], ["--mode", "text", "--json"])
        self.assertEqual(dr.tool_args("edit-note", ("Inbox/노트", "--operation", "append"), True),
                         ["edit", "Inbox/노트", "--command", "append", "--json"])
        self.assertEqual(dr.tool_args("write-note", ("--folder", "Inbox"), True),
                         ["write", "--directory", "Inbox", "--json"])

    def test_1점0_MCP는_도구명과_필터와_편집_인자를_변환한다(self):
        name, args = mcs.tool_call("search_notes", {"query": "한글", "search_type": "text",
                                  "metadata_filters": {"context_role": "current"}, "page_size": 3}, True)
        self.assertEqual(name, "bm_search")
        self.assertEqual(args, {"query": "한글", "mode": "text", "filters": {"context_role": "current"},
                                "page_size": 3, "output_format": "json"})
        self.assertEqual(mcs.tool_call("edit_note", {"identifier": "노트", "operation": "append"}, True),
                         ("bm_edit", {"identifier": "노트", "command": "append", "output_format": "json"}))

    def test_MCP_도구계약을_설치_버전과_대조한다(self):
        old = {"search_notes", "read_note", "write_note", "edit_note"}
        new = {"bm_search", "bm_read", "bm_write", "bm_edit", "bm_project"}
        self.assertTrue(mcs.tool_contract(0, old)[0])
        self.assertTrue(mcs.tool_contract(1, new)[0])
        self.assertFalse(mcs.tool_contract(1, new - {"bm_project"})[0])
        split = (new - {"bm_project"}) | {"bm_project_list"}
        self.assertTrue(mcs.tool_contract(1, split, 1)[0])
        self.assertFalse(mcs.tool_contract(1, new, 1)[0])
        self.assertFalse(mcs.tool_contract(1, old)[0])
        self.assertIn("bm_read", mcs.tool_contract(1, old)[1])
        self.assertFalse(mcs.tool_contract(1, old | new)[0])
        self.assertIn("구형 도구", mcs.tool_contract(1, old | new)[1])
        self.assertFalse(mcs.tool_contract(0, new)[0])

    def test_구버전_도구_인자는_변경하지_않는다(self):
        args = {"search_type": "text", "metadata_filters": {"context_role": "current"}}
        self.assertEqual(mcs.tool_call("search_notes", args, False), ("search_notes", args))
        self.assertEqual(dr.tool_args("search-notes", ("--meta", "context_role=current"), False),
                         ["search-notes", "--meta", "context_role=current"])


class IsolationTests(unittest.TestCase):
    def test_임시_환경은_설정과_캐시를_격리하고_자동_업데이트를_끈다(self):
        cfg, home = Path("temp-cfg"), Path("temp-home")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/real-config", "XDG_CACHE_HOME": "/real-cache",
                                          "HF_HOME": "/real-models", "BASIC_MEMORY_AUTO_UPDATE": "true"}):
            for env in (dr.isolated_env(cfg, home), mcs.isolated_env(cfg, home)):
                self.assertEqual(env["BASIC_MEMORY_AUTO_UPDATE"], "false")
                self.assertEqual(env["XDG_CONFIG_HOME"], str(home / ".config"))
                self.assertEqual(env["XDG_CACHE_HOME"], str(home / ".cache"))
                self.assertEqual(env["HF_HOME"], str(home / ".cache" / "huggingface"))

    def test_isolated_env_drops_credentials_and_other_injection_variables(self):
        sensitive = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HF_TOKEN", "DATABASE_URL",
                     "HTTPS_PROXY", "http_proxy", "GITHUB_TOKEN", "PYTHONPATH", "LD_PRELOAD",
                     "AZURE_CLIENT_SECRET", "FASTMCP_HTTP_ALLOWED_ORIGINS", "LOGFIRE_TOKEN")
        cfg, home = Path("cfg-dir"), Path("home-dir")
        with mock.patch.dict(os.environ, {**dict.fromkeys(sensitive, "synthetic"), "PATH": "test-bin"}):
            for env in (dr.isolated_env(cfg, home, offline=True), mcs.isolated_env(cfg, home)):
                self.assertTrue(set(sensitive).isdisjoint(env))
                self.assertEqual(env["PATH"], "test-bin")
                self.assertEqual(env["APPDATA"], str(home / ".config"))

    def test_isolated_env_drops_callers_basic_memory_settings(self):
        leaked = {"BASIC_MEMORY_DEFAULT_SEARCH_TYPE": "text", "BASIC_MEMORY_HOME": "/real/notes", "HF_HUB_OFFLINE": "1"}
        cfg, home = Path("cfg-dir"), Path("home-dir")
        with mock.patch.dict(os.environ, leaked):
            for env in (dr.isolated_env(cfg, home), mcs.isolated_env(cfg, home)):
                for key in leaked:
                    self.assertNotIn(key, env)
                self.assertEqual(env["BASIC_MEMORY_CONFIG_DIR"], str(cfg))
                self.assertEqual(env["HOME"], str(home))
            self.assertEqual(dr.isolated_env(cfg, home, offline=True)["HF_HUB_OFFLINE"], "1")


def github_slug(heading: str) -> str:
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


class RepoConsistencyTests(unittest.TestCase):
    def md_files(self, include_demo=False):
        return [p for p in ROOT.rglob("*.md") if ".git" not in p.parts and (include_demo or "demo-vault" not in p.parts)]

    def test_examples_parse(self):
        json.loads((ROOT / "examples/claude-mcp.json").read_text(encoding="utf-8"))
        json.loads((ROOT / "examples/tunnel-profile.json").read_text(encoding="utf-8"))
        tomllib.loads((ROOT / "examples/codex-mcp.toml").read_text(encoding="utf-8"))
        plistlib.loads((ROOT / "examples/com.example.ai-vault-tunnel.plist").read_bytes())

    def test_shared_http_examples_agree(self):
        examples = ROOT / "examples"
        url = "http://127.0.0.1:47820/mcp"
        codex = tomllib.loads((examples / "codex-http-mcp.toml").read_text(encoding="utf-8"))["mcp_servers"]["basic-memory"]
        self.assertEqual(codex["url"], url)
        self.assertNotIn("command", codex)
        desktop = json.loads((examples / "claude-proxy-mcp.json").read_text(encoding="utf-8"))["mcpServers"]["basic-memory"]
        self.assertEqual(desktop["command"], "/usr/bin/env")
        self.assertEqual(desktop["args"][0], "-i")
        self.assertEqual(desktop["args"][-2:], ["--transport=streamablehttp", url])
        tunnel = json.loads((examples / "tunnel-http-profile.json").read_text(encoding="utf-8"))["mcp"]
        self.assertEqual(tunnel["server_urls"], [{"channel": "main", "url": url}])
        self.assertEqual(tunnel["startup_wait_timeout"], "60s")
        self.assertNotIn("commands", tunnel)
        service = plistlib.loads((examples / "com.example.ai-vault-http.plist").read_bytes())
        self.assertEqual(service["ProgramArguments"][1:], [
            "mcp", "--transport", "streamable-http", "--host", "127.0.0.1",
            "--port", "47820", "--path", "/mcp", "--project", "ai-vault",
        ])
        self.assertTrue(service["RunAtLoad"])
        self.assertTrue(service["KeepAlive"])

    def test_example_project_ids_agree(self):
        ids = {
            json.loads((ROOT / "examples/claude-mcp.json").read_text(encoding="utf-8"))["mcpServers"]["basic-memory"]["args"][-1],
            tomllib.loads((ROOT / "examples/codex-mcp.toml").read_text(encoding="utf-8"))["mcp_servers"]["basic-memory"]["args"][-1],
            json.loads((ROOT / "examples/tunnel-profile.json").read_text(encoding="utf-8"))["mcp"]["commands"][0]["command"].split()[-1],
        }
        self.assertEqual(ids, {"ai-vault"})

    def test_relative_markdown_links_and_anchors_resolve(self):
        bad = []
        for f in self.md_files():
            text = re.sub(r"```.*?```", "", f.read_text(encoding="utf-8"), flags=re.S)
            for target in re.findall(r"\]\(([^)\s]+)\)", text):
                if re.match(r"^(https?:|mailto:)", target):
                    continue
                path, _, anchor = target.partition("#")
                dest = f if not path else (f.parent / path)
                if not dest.exists():
                    bad.append(f"{f.relative_to(ROOT)} -> {target} (파일 없음)")
                elif anchor and dest.suffix == ".md":
                    heads = {github_slug(m) for m in re.findall(r"^#{1,6}\s+(.+?)\s*$", dest.read_text(encoding="utf-8"), flags=re.M)}
                    if anchor not in heads:
                        bad.append(f"{f.relative_to(ROOT)} -> {target} (앵커 없음)")
        self.assertEqual(bad, [])

    def test_demo_vault_wikilinks_resolve(self):
        vault = ROOT / "examples" / "demo-vault"
        bad = []
        for f in vault.rglob("*.md"):
            for target in re.findall(r"\[\[([^\]|#]+)", f.read_text(encoding="utf-8")):
                if not (vault / f"{target}.md").exists():
                    bad.append(f"{f.relative_to(vault)} -> [[{target}]]")
        self.assertEqual(bad, [])

    def test_demo_vault_has_current_and_history_roles(self):
        roles = {}
        for f in (ROOT / "examples" / "demo-vault").rglob("*.md"):
            roles[f.name] = vd._front_value(f, "context_role")
        self.assertEqual(roles["Sample-Notes-App.md"], "current")
        self.assertEqual(roles["2026-01-05-검색-검증.md"], "history")

    def test_scripts_compile_and_guard_precedes_tomllib(self):
        for s in (ROOT / "scripts").glob("*.py"):
            src = s.read_text(encoding="utf-8")
            compile(src, str(s), "exec")  # 문법 검사만 (파일을 쓰지 않음)
            if "import tomllib" in src:
                self.assertLess(src.index("sys.version_info < (3, 11)"), src.index("import tomllib"), s.name)

    def test_handoff_template_and_instructions_carry_the_new_fields(self):
        handoff = (ROOT / "templates/handoff.md").read_text(encoding="utf-8")
        for key in ("## 현재 상태", "## 보류·금지 범위", "## 확인된 사실 / 추정", "빌드·테스트", "설치·실제 실행", "실사용"):
            self.assertIn(key, handoff)
        for rel in ("prompts/shared-context.md", "templates/vault-readme.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("보류·금지", text, rel)
        self.assertIn("search_type", (ROOT / "prompts/roundtrip-test.md").read_text(encoding="utf-8"))  # 검색이 비었을 때의 text 대체

    def test_chat_verification_prompt_does_not_name_the_sections_it_tests(self):
        doc = (ROOT / "docs/chat-verification.md").read_text(encoding="utf-8")
        section = doc.split("### 프롬프트", 1)[1].split("### 판정표", 1)[0]
        prompt = "\n".join(line for line in section.splitlines() if line.startswith(">"))  # 인용된 프롬프트 본문만
        self.assertIn("Sample Notes App", prompt)
        for name in ("현재 상태", "보류·금지"):
            self.assertNotIn(name, prompt, "프롬프트가 구획 이름을 알려 주면 규칙을 따랐는지 구별할 수 없다")
        table = doc.split("### 판정표", 1)[1].split("## 시험 2", 1)[0]
        self.assertEqual(len(re.findall(r"^\| [1-8] \|", table, flags=re.M)), 8)

    def test_ci_installs_the_basic_memory_version_the_docs_say_was_verified(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        pinned = re.findall(r'\{ os: ubuntu-latest, bm: "(\d+\.\d+\.\d+)", experimental: false \}', ci)
        self.assertEqual(pinned, ["1.1.0"], "필수 Ubuntu 연동 테스트는 Basic Memory 1.1.0")
        version = pinned[0]
        for rel in ("README.md", "README.en.md", "docs/status.md"):
            doc = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn(f"Basic Memory {version}", doc, rel)
            self.assertNotIn("CI의 고정 연동 시험 대상은 Basic Memory 0.22.1", doc, rel)
            self.assertNotIn("CI pins Basic Memory 0.22.1 for its required integration test", doc, rel)

    def test_license_is_mit_and_linked_from_readme(self):
        lic = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertTrue(lic.startswith("MIT License"))
        self.assertRegex(lic, r"Copyright \(c\) 20\d\d \S+")
        self.assertIn("[MIT](LICENSE)", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_display_name_is_consistent_in_docs(self):
        """문서의 호칭은 AI-Vault로 통일 (짧은 'Vault(`ai-vault`)' 표기는 바꾸기 전까지 쓰지 않음)."""
        offenders = [str(f.relative_to(ROOT)) for f in self.md_files() if re.search(r"(?<![A-Za-z-])Vault\(`ai-vault`\)", f.read_text(encoding="utf-8"))]
        self.assertEqual(offenders, [])

    def test_no_secrets_emails_or_personal_paths_in_repo(self):
        pat = re.compile("|".join(r.pattern for r in vd.SECRET_PATTERNS.values()))
        email = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")
        user_path = re.compile(r"(?:/Users/|/home/|C:\\Users\\)(?!me\b|name\b|USER\b|you\b)[A-Za-z0-9._-]+")
        home = str(Path.home())
        hits = []
        for f in ROOT.rglob("*"):
            if f.is_file() and ".git" not in f.parts and f.suffix in {".md", ".json", ".toml", ".py", ".plist", ".sh", ".yml", ".yaml"}:
                t = f.read_text(encoding="utf-8", errors="ignore")
                if pat.search(t) or email.search(t) or user_path.search(t) or (len(home) > 5 and home in t):
                    hits.append(str(f.relative_to(ROOT)))
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
