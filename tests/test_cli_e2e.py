"""Jizai RPG CLI 端到端测试与顶层包导出校验。

覆盖：
- `jizai_rpg` 顶层统一导出与懒加载；
- `jizai-rpg vxace summary|inspect|diff|wash|mute`（默认文本输出与 `--json`，dry_run 与 `--apply`，`--sync-dataex`）；
- `jizai-rpg ui` 真实回环拉起（正常模式与 `--read-only` 模式），校验 `/api/rpg/status`、
  `/ext/rpg_studio/rpg.js` 与 `POST /api/rpg/vxace/open`（200）及优雅退出零 `ResourceWarning`。
"""

from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import jizai_rpg
from jizai_rpg import cli as rpg_cli
from jizai_rpg.marshal48 import RubyObject, RubyRawStr, RubySymbol, dump_marshal
try:
    from test_marshal48_and_vxace import (
        _build_standard_save_bytes,
        _build_synthetic_database,
    )
except ImportError:
    from tests.test_marshal48_and_vxace import (
        _build_standard_save_bytes,
        _build_synthetic_database,
    )

REPO_ROOT = Path(__file__).resolve().parents[1]


def _extract_url_and_token(raw_line: str) -> tuple[str, int, str]:
    parsed = urlsplit(raw_line.strip())
    assert parsed.scheme == "http", raw_line
    assert parsed.hostname in ("127.0.0.1", "localhost", "::1"), raw_line
    assert parsed.port is not None, raw_line
    frag = parse_qs(parsed.fragment)
    token = frag.get("token", [""])[0]
    assert token, f"Missing token in fragment: {raw_line}"
    assert frag.get("panel") == ["rpg_studio"], f"Missing panel=rpg_studio in fragment: {raw_line}"
    return parsed.hostname, parsed.port, token


def _http_call(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    with closing(http.client.HTTPConnection(host, port, timeout=5)) as conn:
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()


class TestTopLevelExports(unittest.TestCase):
    def test_unified_exports_accessible(self) -> None:
        expected = {
            "PLUGIN_NAME",
            "UI_PLUGIN_DIR",
            "VXACE_SOUND_LABELS",
            "MarshalError",
            "MarshalReader",
            "MarshalWriter",
            "MvMzCdpAdapter",
            "MvMzError",
            "VxAceError",
            "VxAceWorkspace",
            "__version__",
            "apply_byte_patches",
            "attach_to_engine",
            "build_mvmz_jct_bundle",
            "dump_marshal",
            "dump_marshal_chunks",
            "encode_marshal_long",
            "parse_all_chunks",
            "register_rpg_plugin",
            "unwrap_str",
        }
        self.assertTrue(expected.issubset(set(jizai_rpg.__all__)))
        for name in expected:
            self.assertTrue(hasattr(jizai_rpg, name), f"Missing export: {name}")
            self.assertIsNotNone(getattr(jizai_rpg, name))
        self.assertEqual(jizai_rpg.PLUGIN_NAME, "rpg_studio")
        self.assertTrue(jizai_rpg.UI_PLUGIN_DIR.is_dir())


class TestCliVxAceCommands(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.game_dir = self.root / "SampleVxAce"
        self.data_dir = self.game_dir / "Data"
        self.save_dir = self.game_dir / "Save"
        self.save_dir.mkdir(parents=True, exist_ok=True)
        _build_synthetic_database(self.data_dir)
        (self.save_dir / "Save01.rvdata2").write_bytes(
            _build_standard_save_bytes(gold=1200, map_id=1, x=10, y=15)
        )
        (self.save_dir / "Save02.rvdata2").write_bytes(
            _build_standard_save_bytes(gold=6500, map_id=12, x=4, y=9)
        )

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            code = rpg_cli.main(argv)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_pending_transfer_locations(self):
        from jizai_rpg.vxace import VxAceWorkspace
        VxAceWorkspace(self.game_dir).mutate_save("Save01.rvdata2", {"teleport": {"map_id": 12, "x": 7, "y": 8}})
        for args in (["inspect", str(self.game_dir), "Save01.rvdata2"],
                     ["diff", str(self.game_dir), "Save01.rvdata2", "Save02.rvdata2"]):
            code, out, err = self._run_cli(["vxace", *args])
            self.assertEqual(code, 0, err)
            self.assertRegex(out, r"预约传送.*#12.*\(7, 8\)")
            self.assertRegex(out, r"当前地图.*#1 .*\(10, 15\)")

    def test_summary_inspect_and_diff_both_modes(self) -> None:
        # summary (默认文本 + --json)
        code, out, err = self._run_cli(["vxace", "summary", str(self.game_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("洁净室幻想录", out)
        self.assertIn("Save01.rvdata2", out)

        code, out, err = self._run_cli(["vxace", "summary", str(self.game_dir), "--json"])
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        self.assertTrue(summary["valid"])
        self.assertEqual(summary["save_count"], 2)
        self.assertFalse(summary["has_dataex_cache"])

        # inspect (默认文本 + --json)
        code, out, err = self._run_cli(["vxace", "inspect", str(self.game_dir), "Save01.rvdata2"])
        self.assertEqual(code, 0, err)
        self.assertIn("金币: 1200", out)
        self.assertIn("伊利亚斯维尔", out)

        code, out, err = self._run_cli(["vxace", "inspect", str(self.game_dir), "Save01.rvdata2", "--json"])
        self.assertEqual(code, 0, err)
        snap = json.loads(out)
        self.assertEqual(snap["gold"], 1200)
        self.assertEqual(snap["map_id"], 1)

        # diff (默认文本 + --json)
        code, out, err = self._run_cli(
            ["vxace", "diff", str(self.game_dir), "Save01.rvdata2", "Save02.rvdata2"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Save01.rvdata2 -> Save02.rvdata2", out)
        self.assertIn("+5300", out)

        code, out, err = self._run_cli(
            ["vxace", "diff", str(self.game_dir), "Save01.rvdata2", "Save02.rvdata2", "--json"]
        )
        self.assertEqual(code, 0, err)
        diff = json.loads(out)
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["gold"]["delta"], 5300)

    def test_wash_dry_run_default_and_apply(self) -> None:
        save_path = self.save_dir / "Save01.rvdata2"
        orig_bytes = save_path.read_bytes()

        # 默认 dry_run 不改盘
        code, out, err = self._run_cli(["vxace", "wash", str(self.game_dir), "Save01.rvdata2", "--json"])
        self.assertEqual(code, 0, err)
        dry = json.loads(out)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["applied"])
        self.assertGreater(dry["name_updates"], 0)
        self.assertEqual(save_path.read_bytes(), orig_bytes)
        self.assertFalse((self.save_dir / "_versions").exists())

        # 默认文本输出也包含干跑提示
        code, text_out, err = self._run_cli(["vxace", "wash", str(self.game_dir), "Save01.rvdata2"])
        self.assertEqual(code, 0, err)
        self.assertIn("干跑预演", text_out)
        self.assertIn("--apply", text_out)

        # --apply 实际落盘并创建备份
        code, out, err = self._run_cli(
            ["vxace", "wash", str(self.game_dir), "Save01.rvdata2", "--apply", "--json"]
        )
        self.assertEqual(code, 0, err)
        applied = json.loads(out)
        self.assertFalse(applied["dry_run"])
        self.assertTrue(applied["applied"])
        self.assertTrue(Path(applied["backup_path"]).is_file())

        # 回读验证中文名已生效
        code, out, _ = self._run_cli(["vxace", "inspect", str(self.game_dir), "Save01.rvdata2", "--json"])
        self.assertEqual(code, 0)
        actors = {a["actor_id"]: a["name"] for a in json.loads(out)["actors"]}
        self.assertEqual(actors[1], "路卡")
        self.assertEqual(actors[2], "爱丽丝")

    def test_mute_dry_run_apply_and_dataex_sync_flags(self) -> None:
        sys_path = self.data_dir / "System.rvdata2"
        orig_sys = sys_path.read_bytes()

        # 准备超大 DataEx.rvdata2 测试跳过保护与 --sync-dataex
        dx_sys = RubyObject(
            "RPG::System",
            {
                "@game_title": "洁净室幻想录",
                "@switches": [None],
                "@variables": [None],
                "@sounds": [
                    RubyObject("RPG::SE", {"@name": f"SE_{i}", "@volume": 80, "@pitch": 100})
                    for i in range(7)
                ],
            },
        )
        large_dx = dump_marshal(
            {
                RubySymbol("system"): dx_sys,
                RubySymbol("pad"): RubyRawStr(b"A" * (16 * 1024 * 1024 + 512)),
            }
        )
        dx_path = self.data_dir / "DataEx.rvdata2"
        dx_path.write_bytes(large_dx)

        # 默认 dry_run 不改盘且大缓存报告 skipped_large_cache
        code, out, err = self._run_cli(["vxace", "mute", str(self.game_dir), "--json"])
        self.assertEqual(code, 0, err)
        dry = json.loads(out)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["applied"])
        self.assertEqual(dry["dataex_sync"]["action"], "skipped_large_cache")
        self.assertEqual(sys_path.read_bytes(), orig_sys)

        # 默认文本输出验证
        code, txt_out, err = self._run_cli(["vxace", "mute", str(self.game_dir), "--indices", "0,1"])
        self.assertEqual(code, 0, err)
        self.assertIn("skipped_large_cache", txt_out)

        # --apply --sync-dataex 同步补丁超大缓存
        code, out, err = self._run_cli(
            [
                "vxace",
                "mute",
                str(self.game_dir),
                "--indices",
                "0,1,2,3,6",
                "--apply",
                "--sync-dataex",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        applied = json.loads(out)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["dataex_sync"]["action"], "patched")
        self.assertTrue(applied["dataex_sync"]["applied"])
        self.assertTrue(Path(applied["dataex_sync"]["backup_path"]).is_file())

    def test_error_handling_returns_nonzero(self) -> None:
        code, out, err = self._run_cli(
            ["vxace", "inspect", str(self.game_dir), "../Data/System.rvdata2", "--json"]
        )
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["error"])

        code, out, err = self._run_cli(
            ["vxace", "mute", str(self.game_dir), "--indices", "bad"]
        )
        self.assertEqual(code, 1)
        self.assertIn("错误:", err)

    def test_vxace_strips_quotes_and_falls_back_from_files(self) -> None:
        (self.game_dir / "Game.exe").write_bytes(b"VX_EXE")
        for raw_dir in (
            f'"{self.game_dir}"',
            f"'{self.game_dir}'",
            f'  "{self.game_dir}"  ',
            f'"{self.game_dir / "Game.exe"}"',
            f'"{self.game_dir / "Save" / "Save01.rvdata2"}"',
            f'"{self.game_dir / "Data" / "System.rvdata2"}"',
        ):
            code, out, err = self._run_cli(["vxace", "summary", raw_dir, "--json"])
            self.assertEqual(code, 0, (raw_dir, err))
            summary = json.loads(out)
            self.assertTrue(summary["valid"], raw_dir)
            self.assertEqual(summary["game_dir"], str(self.game_dir.resolve()), raw_dir)
            self.assertEqual(summary["save_count"], 2, raw_dir)

        code, out, err = self._run_cli(["vxace", "summary", '""', "--json"])
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertIn("empty", payload["error"].lower())

    def test_vxace_directory_self_fallback_unc_blocking_and_root_save_layout_text(self) -> None:
        # 1. 直接传入 Data/ 或 Save/ 子目录本身时自动回退至游戏根目录
        for raw_dir in (
            str(self.game_dir / "Data"),
            f'"{self.game_dir / "Save"}"',
            f"'{self.game_dir / 'Data'}'",
        ):
            code, out, err = self._run_cli(["vxace", "summary", raw_dir, "--json"])
            self.assertEqual(code, 0, (raw_dir, err))
            summary = json.loads(out)
            self.assertTrue(summary["valid"], raw_dir)
            self.assertEqual(summary["game_dir"], str(self.game_dir.resolve()), raw_dir)

        # 普通非游戏目录 misc/data 不得误回退至父目录
        misc_data = self.root / "plain_holder" / "data"
        misc_data.mkdir(parents=True)
        self.assertEqual(rpg_cli._normalize_cli_game_dir(str(misc_data)), misc_data.resolve())

        # 2. Windows UNC / 设备路径必须在调用 Path.resolve() 之前即抛 ValueError 拦截
        unc_inputs = (
            r"\\attacker.invalid\share\game",
            "//attacker.invalid/share/game",
            r"\\?\UNC\attacker.invalid\share\game",
            r"\\.\pipe\rpg_pipe",
            r'"\\attacker.invalid\share\game"',
        )
        with patch.object(Path, "resolve", side_effect=AssertionError("Path.resolve must not run on UNC")):
            for bad_unc in unc_inputs:
                with self.assertRaises(ValueError):
                    rpg_cli._normalize_cli_game_dir(bad_unc)
                code, out, err = self._run_cli(["vxace", "summary", bad_unc, "--json"])
                self.assertEqual(code, 1, (bad_unc, out, err))
                payload = json.loads(out)
                self.assertFalse(payload["ok"])
                self.assertIn("unc", payload["error"].lower())

        # 3. 原版根目录存档布局（save_in_root=True）与帮助文案兼容两种布局
        root_game = self.root / "RootLayoutVxAce"
        _build_synthetic_database(root_game / "Data")
        (root_game / "Save01.rvdata2").write_bytes(
            _build_standard_save_bytes(gold=555, map_id=1, x=2, y=3)
        )
        code, txt_out, err = self._run_cli(["vxace", "summary", str(root_game)])
        self.assertEqual(code, 0, err)
        self.assertIn("根目录布局", txt_out)
        self.assertIn("Save01.rvdata2", txt_out)

        parser = rpg_cli.build_parser()
        sum_help = parser._subparsers._group_actions[0].choices["vxace"]._subparsers._group_actions[0].choices["summary"].format_help()
        wash_help = parser._subparsers._group_actions[0].choices["vxace"]._subparsers._group_actions[0].choices["wash"].format_help()
        self.assertIn("根目录", sum_help)
        self.assertIn("根目录", wash_help)


class TestCliUiEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.game_dir = self.root / "UiVxAceGame"
        _build_synthetic_database(self.game_dir / "Data")
        save_dir = self.game_dir / "Save"
        save_dir.mkdir(parents=True, exist_ok=True)
        (save_dir / "Save01.rvdata2").write_bytes(_build_standard_save_bytes(gold=777, map_id=1, x=2, y=3))

    def _spawn_ui(self, extra_args: list[str]) -> tuple[subprocess.Popen[str], str, int, str]:
        home_dir = self.root / f"home_{time.monotonic_ns()}"
        env = {
            **os.environ,
            "PYTHONPATH": str(REPO_ROOT),
            "JIZAIHOU_DISABLE_PLUGINS": "0",
            "JIZAIHOU_DISABLED_PLUGINS": "",
            "PYTHONUNBUFFERED": "1",
        }
        cmd = [
            sys.executable,
            "-B",
            "-W",
            "error::ResourceWarning",
            "-m",
            "jizai_rpg.cli",
            "ui",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--no-browser",
            "--home",
            str(home_dir),
            *extra_args,
        ]
        popen_kwargs: dict[str, object] = {
            "cwd": str(REPO_ROOT),
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]

        line = ""
        deadline = time.monotonic() + 15.0
        assert proc.stdout is not None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            line = proc.stdout.readline()
            if line.strip():
                break
            time.sleep(0.05)

        if not line.strip():
            stderr_text = proc.stderr.read() if proc.stderr else ""
            proc.kill()
            proc.wait(timeout=5)
            self.fail(f"jizai-rpg ui did not print URL within timeout. stderr:\n{stderr_text}")

        host, port, token = _extract_url_and_token(line)
        return proc, host, port, token

    def _stop_proc(self, proc: subprocess.Popen[str]) -> str:
        try:
            if proc.poll() is None:
                if os.name == "nt":
                    proc.terminate()
                else:
                    proc.terminate()
            _, stderr_text = proc.communicate(timeout=8)
            return stderr_text or ""
        finally:
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_ui_loopback_mounts_backend_assets_and_vxace_open(self) -> None:
        proc, host, port, token = self._spawn_ui([])
        try:
            # 1. GET /api/rpg/status -> 200
            status_code, _, raw = _http_call(host, port, "GET", "/api/rpg/status", token=token)
            self.assertEqual(status_code, 200, raw)
            status_data = json.loads(raw.decode("utf-8"))
            self.assertEqual(status_data["plugin"], "rpg_studio")
            self.assertFalse(status_data["vxace"]["loaded"])

            # 2. GET /ext/rpg_studio/rpg.js -> 200
            js_code, js_headers, js_raw = _http_call(host, port, "GET", "/ext/rpg_studio/rpg.js")
            self.assertEqual(js_code, 200)
            self.assertEqual(js_headers.get("Content-Type"), "text/javascript; charset=utf-8")
            self.assertIn(b"export function activate", js_raw)

            # 3. POST /api/rpg/vxace/open -> 200
            open_code, _, open_raw = _http_call(
                host,
                port,
                "POST",
                "/api/rpg/vxace/open",
                token=token,
                body={"game_dir": str(self.game_dir)},
            )
            self.assertEqual(open_code, 200, open_raw)
            opened = json.loads(open_raw.decode("utf-8"))
            self.assertTrue(opened["ok"])
            self.assertEqual(opened["game_title"], "洁净室幻想录")
            self.assertEqual(opened["save_count"], 1)
        finally:
            stderr_text = self._stop_proc(proc)
        self.assertNotIn("ResourceWarning", stderr_text)

    def test_ui_read_only_mode_issues_readonly_token(self) -> None:
        proc, host, port, ro_token = self._spawn_ui(["--read-only"])
        try:
            # 只读令牌可以读取 /api/rpg/status 和打开目录
            code, _, raw = _http_call(host, port, "GET", "/api/rpg/status", token=ro_token)
            self.assertEqual(code, 200, raw)

            code, _, raw = _http_call(host, port, "GET", "/api/ui/manifest", token=ro_token)
            self.assertEqual(code, 200, raw)
            manifest = json.loads(raw.decode("utf-8"))
            self.assertEqual(manifest["auth_role"], "read_only")
            self.assertTrue(manifest["read_only"])

            # 只读令牌调用写接口 /api/rpg/arm 被拒绝 403 readonly_token
            code, _, raw = _http_call(host, port, "POST", "/api/rpg/arm", token=ro_token, body={})
            self.assertEqual(code, 403, raw)
            self.assertEqual(json.loads(raw.decode("utf-8")), {"error": "readonly_token"})
        finally:
            stderr_text = self._stop_proc(proc)
        self.assertNotIn("ResourceWarning", stderr_text)

    def test_ui_in_process_graceful_shutdown_zero_resource_warning(self) -> None:
        """在进程内触发正常退出路径，确认 workbench 与 engine 均干净关闭、零 ResourceWarning。"""
        from jizaihou.bridges.web_ui import JizaiWebWorkbench
        from jizaihou.engine import JizaiEngine

        captured: list[JizaiWebWorkbench] = []
        orig_enter = JizaiWebWorkbench.__enter__

        def _spy_enter(self_wb: JizaiWebWorkbench) -> JizaiWebWorkbench:
            wb = orig_enter(self_wb)
            captured.append(wb)
            return wb

        buf = io.StringIO()
        engine = JizaiEngine(home=self.root / "inproc_home", load_plugins=False, drivers=[])
        result_holder: list[int] = []

        def _worker() -> None:
            with patch.object(JizaiWebWorkbench, "__enter__", _spy_enter), redirect_stdout(buf):
                rc = rpg_cli.main(["ui", "--host", "127.0.0.1", "--port", "0", "--no-browser"], engine=engine)
                result_holder.append(rc)

        try:
            with patch("jizaihou.bridges.web_ui._BUILTIN_UI_PLUGINS", ()):
                t = threading.Thread(target=_worker, daemon=True)
                t.start()
                deadline = time.monotonic() + 5.0
                while not captured and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(len(captured), 1)
                wb = captured[0]
                # 发一次真实请求后再优雅 stop
                code, _, raw = _http_call(wb.host, wb.port, "GET", "/api/rpg/status", token=wb.token)
                self.assertEqual(code, 200, raw)
                wb.stop()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(result_holder, [0])
        finally:
            engine.close()

        self.assertIn("http://127.0.0.1:", buf.getvalue())
        self.assertIn("panel=rpg_studio", buf.getvalue())

    def test_ui_missing_jizaihou_prints_friendly_guide_without_traceback(self) -> None:
        script = r"""
import sys
sys.modules["jizaihou"] = None
sys.modules["jizaihou.bridges"] = None
sys.modules["jizaihou.bridges.web_ui"] = None
sys.modules["jizaihou.engine"] = None
from jizai_rpg import cli
raise SystemExit(cli.main(["ui", "--no-browser"]))
"""
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        proc = subprocess.run(
            [sys.executable, "-B", "-W", "error::ResourceWarning", "-c", script],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertIn("jizaihou", proc.stderr)
        self.assertIn("安装", proc.stderr)
        self.assertIn('pip install --no-deps "git+https://github.com/zanex-dev/jizaihou.git"', proc.stderr)
        self.assertIn("uv pip install", proc.stderr)
        self.assertNotIn("  pip install jizaihou\n", proc.stderr)
        self.assertIn("jizai-rpg vxace", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertNotIn("ResourceWarning", proc.stderr)


if __name__ == "__main__":
    unittest.main()
