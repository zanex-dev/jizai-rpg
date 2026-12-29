"""Jizai RPG Web 工作台后端插件（``rpg_studio``）全量路由、安全门控与生命周期测试。

全程使用临时 home、``JizaiEngine(home=..., load_plugins=False, drivers=[])``、
合成 VX Ace 存档夹具与 mock CDP 会话，不产生真实桌面输入或真实进程写入。
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from email.message import Message
import gc
import http.client
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jizaihou import JizaiEngine
from jizaihou.analyzer.jct_bundle import load_jct_bundle
from jizaihou.bridges.web_ui import HttpJsonError, JizaiWebWorkbench

from jizai_rpg.marshal48 import (
    RubyObject,
    RubySymbol,
    RubyUserDef,
    dump_marshal_chunks,
    parse_all_chunks,
    resolve_link,
    unwrap_bool,
    unwrap_int,
)
from jizai_rpg.workbench_plugin import (
    PLUGIN_NAME,
    UI_PLUGIN_DIR,
    _spawn_detached_process,
    attach_to_engine,
    register_rpg_plugin,
)
try:
    from test_marshal48_and_vxace import (
        _build_standard_save_bytes,
        _build_synthetic_database,
    )
    from test_mvmz import MockMvMzRuntime
except ImportError:
    from tests.test_marshal48_and_vxace import (
        _build_standard_save_bytes,
        _build_synthetic_database,
    )
    from tests.test_mvmz import MockMvMzRuntime

_ALL_RPG_ROUTES: tuple[tuple[str, str], ...] = (
    ("GET", "/api/rpg/status"),
    ("POST", "/api/rpg/arm"),
    ("POST", "/api/rpg/disarm"),
    ("GET", "/api/rpg/library"),
    ("POST", "/api/rpg/library/remove"),
    ("POST", "/api/rpg/detect"),
    ("POST", "/api/rpg/vxace/open"),
    ("GET", "/api/rpg/vxace/database"),
    ("GET", "/api/rpg/vxace/save"),
    ("GET", "/api/rpg/vxace/switches"),
    ("GET", "/api/rpg/vxace/variables"),
    ("POST", "/api/rpg/vxace/diff"),
    ("POST", "/api/rpg/vxace/mutate"),
    ("POST", "/api/rpg/vxace/wash_names"),
    ("POST", "/api/rpg/vxace/sounds"),
    ("GET", "/api/rpg/vxace/backups"),
    ("POST", "/api/rpg/vxace/restore"),
    ("GET", "/api/rpg/vxace/live"),
    ("GET", "/api/rpg/vxace/map/routes"),
    ("GET", "/api/rpg/vxace/scout"),
    ("GET", "/api/rpg/vxace/doctor"),
    ("GET", "/api/rpg/mvmz/scan"),
    ("POST", "/api/rpg/mvmz/launch"),
    ("POST", "/api/rpg/mvmz/connect"),
    ("GET", "/api/rpg/mvmz/inspect"),
    ("POST", "/api/rpg/mvmz/mutate"),
    ("GET", "/api/rpg/mvmz/jct"),
    ("GET", "/api/rpg/backup/auto/status"),
    ("POST", "/api/rpg/backup/auto/config"),
    ("POST", "/api/rpg/backup/auto/run"),
    ("POST", "/api/rpg/backup/auto/restore"),
    ("GET", "/api/rpg/backup/auto/diff"),
)

_WRITE_ROUTES: tuple[str, ...] = (
    "/api/rpg/arm",
    "/api/rpg/disarm",
    "/api/rpg/library/remove",
    "/api/rpg/vxace/mutate",
    "/api/rpg/vxace/wash_names",
    "/api/rpg/vxace/sounds",
    "/api/rpg/vxace/restore",
    "/api/rpg/mvmz/mutate",
    "/api/rpg/mvmz/launch",
    "/api/rpg/backup/auto/config",
    "/api/rpg/backup/auto/run",
    "/api/rpg/backup/auto/restore",
)

_ARMED_WRITE_ROUTES: tuple[str, ...] = (
    "/api/rpg/vxace/mutate",
    "/api/rpg/vxace/wash_names",
    "/api/rpg/vxace/sounds",
    "/api/rpg/vxace/restore",
    "/api/rpg/mvmz/mutate",
    "/api/rpg/mvmz/launch",
    "/api/rpg/backup/auto/restore",
)


def _build_rgss3_standard_save_bytes(
    *,
    gold: int = 1200,
    map_id: int = 1,
    x: int = 10,
    y: int = 15,
) -> bytes:
    """合成含 RGSS3 标准预约传送字段的 VX Ace 存档（兼容安全跨地图传送契约）。"""
    header = {
        RubySymbol("playtime_s"): "03:45:12",
        RubySymbol("frame_count"): 810720,
        RubySymbol("characters"): [["Actor1", 0]],
    }
    actor1 = RubyObject(
        "Game_Actor",
        {
            "@actor_id": 1,
            "@name": "Luka",
            "@nickname": "Novice Hero",
            "@class_id": 1,
            "@level": 12,
            "@hp": 420,
            "@mp": 85,
            "@cached_name_ref": "Unused",
        },
    )
    actor2 = RubyObject(
        "Game_Actor",
        {
            "@actor_id": 2,
            "@name": "Alice",
            "@nickname": "Monster Lord",
            "@class_id": 2,
            "@level": 18,
            "@hp": 650,
            "@mp": 210,
        },
    )
    actor3 = RubyObject(
        "Game_Actor",
        {
            "@actor_id": 3,
            "@name": "Sonya",
            "@nickname": "KeepMe",
            "@class_id": 3,
            "@level": 10,
            "@hp": 310,
            "@mp": 140,
        },
    )
    contents = {
        RubySymbol("system"): RubyObject(
            "Game_System",
            {
                "@save_disabled": False,
                "@menu_disabled": False,
                "@encounter_disabled": False,
                "@formation_disabled": False,
                "@save_count": 7,
            },
        ),
        RubySymbol("switches"): RubyObject("Game_Switches", {"@data": [None, True, False, None]}),
        RubySymbol("variables"): RubyObject("Game_Variables", {"@data": [None, 25, None, -12]}),
        RubySymbol("actors"): RubyObject("Game_Actors", {"@data": [None, actor1, actor2, actor3]}),
        RubySymbol("party"): RubyObject(
            "Game_Party",
            {
                "@gold": gold,
                "@steps": 321,
                "@actors": [1, 2],
                "@items": {1: 5, 2: 2},
                "@weapons": {1: 1},
                "@armors": {1: 2},
            },
        ),
        RubySymbol("map"): RubyObject(
            "Game_Map",
            {
                "@map_id": map_id,
                "@tile_table": RubyUserDef("Table", b"\x01\x00\x00\x00\x02\x00\x00\x00"),
            },
        ),
        RubySymbol("player"): RubyObject(
            "Game_Player",
            {
                "@x": x,
                "@y": y,
                "@real_x": float(x),
                "@real_y": float(y),
                "@move_speed": 4,
                "@through": False,
                "@transferring": False,
                "@new_map_id": 0,
                "@new_x": 0,
                "@new_y": 0,
                "@new_direction": 0,
            },
        ),
    }
    return dump_marshal_chunks([header, contents])


class FakeCdpSession:
    """带关闭计数的可追踪伪 CDP 会话，用于验证切换连接与停机回收。"""

    def __init__(self, ws_url: str, runtime: MockMvMzRuntime) -> None:
        self.ws_url = ws_url
        self.runtime = runtime
        self.closed = False
        self.close_count = 0

    def evaluate_json(self, expr: str) -> dict:
        if self.closed:
            raise RuntimeError("session already closed")
        return self.runtime.eval_js(expr)

    def close(self) -> None:
        self.closed = True
        self.close_count += 1


class FakeVxAceLiveProbe:
    """带上下文关闭追踪的离线 VX Ace 活体探针桩（零真实进程访问）。"""

    def __init__(
        self,
        pid: int,
        *,
        game_dir: Path | None = None,
        overview_override: dict | None = None,
        overview_error: Exception | None = None,
    ) -> None:
        self.pid = pid
        self.game_dir = game_dir
        self.overview_override = overview_override
        self.overview_error = overview_error
        self.entered = False
        self.closed = False
        self.exit_count = 0
        self.calls: list[tuple[bool, tuple[int, int] | None]] = []

    def __enter__(self) -> FakeVxAceLiveProbe:
        self.entered = True
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.closed = True
        self.exit_count += 1

    def get_overview(
        self,
        *,
        include_route: bool = False,
        goal: tuple[int, int] | None = None,
    ) -> dict:
        self.calls.append((include_route, goal))
        if self.overview_error is not None:
            raise self.overview_error
        if self.overview_override is not None:
            return dict(self.overview_override)
        route_payload = None
        if include_route:
            route_payload = {
                "map_id": 1,
                "map_name": "伊利亚斯维尔",
                "start": [10, 15],
                "goal": list(goal) if goal is not None else None,
                "reachable": True,
                "steps": 6,
                "segments": [{"direction": "右", "steps": 6, "to": [16, 15]}],
            }
        return {
            "engine": "vxace",
            "mode": "live_native",
            "pid": self.pid,
            "game_dir": str(self.game_dir) if self.game_dir is not None else None,
            "layout_source": "save",
            "map": {"found": True, "map_id": 1, "map_name": "伊利亚斯维尔"},
            "player": {"found": True, "source": "live_player_memory", "x": 10, "y": 15, "direction": 2},
            "party": {"found": True, "gold": 1200, "steps": 321, "in_battle": False},
            "route": route_payload,
        }


class RpgWorkbenchPluginTests(unittest.TestCase):
    """覆盖全量 `/api/rpg/*` 路由、安全门禁、读写闭环、审计链与停机/卸载契约。"""

    ADMIN_TOKEN = "rpg-admin-token"
    READER_TOKEN = "rpg-reader-token"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

        self.env_patch = patch.dict(
            os.environ,
            {
                "JIZAIHOU_DISABLE_PLUGINS": "0",
                "JIZAIHOU_DISABLED_PLUGINS": "",
                "JIZAIHOU_SUITE_HOME": "",
                "SHINOBU_SUITE_HOME": "",
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        # 合成 VX Ace 游戏目录（含 Data/ 与两份不同状态的 RGSS3 标准存档）
        self.game_dir = self.root / "vxace_game"
        _build_synthetic_database(self.game_dir / "Data")
        save_dir = self.game_dir / "Save"
        save_dir.mkdir(parents=True, exist_ok=True)
        (save_dir / "Save01.rvdata2").write_bytes(
            _build_rgss3_standard_save_bytes(gold=1200, map_id=1, x=10, y=15)
        )
        (save_dir / "Save02.rvdata2").write_bytes(
            _build_rgss3_standard_save_bytes(gold=5400, map_id=12, x=4, y=7)
        )

        # 合成 MV/MZ 运行时与可追踪 Fake CDP 会话工厂及进程启动器
        self.runtime = MockMvMzRuntime()
        self.created_sessions: list[FakeCdpSession] = []
        self.fail_next_connect = False
        self.launched_processes: list[tuple[list[str], Path]] = []
        self.fail_next_launch = False

        def cdp_factory(ws_url: str) -> FakeCdpSession:
            if self.fail_next_connect:
                self.fail_next_connect = False
                raise OSError("simulated cdp connection refused")
            sess = FakeCdpSession(ws_url, self.runtime)
            self.created_sessions.append(sess)
            return sess

        def fake_launcher(args: list[str], cwd: Path) -> SimpleNamespace:
            if self.fail_next_launch:
                self.fail_next_launch = False
                raise OSError("simulated spawn failure")
            self.launched_processes.append((list(args), Path(cwd)))
            return SimpleNamespace(pid=42424)

        self.cdp_factory = cdp_factory
        self.process_launcher = fake_launcher

        self.live_processes: list[dict] = [
            {"pid": 3456, "name": "Game.exe", "exe_path": "C:\\Mock\\Game.exe"}
        ]
        self.live_finder_calls = 0
        self.live_finder_error: Exception | None = None
        self.live_probe_error: Exception | None = None
        self.live_overview_error: Exception | None = None
        self.live_overview_override: dict | None = None
        self.created_live_probes: list[FakeVxAceLiveProbe] = []

        def fake_process_finder() -> list[dict]:
            self.live_finder_calls += 1
            if self.live_finder_error is not None:
                raise self.live_finder_error
            return [dict(item) for item in self.live_processes]

        def fake_live_probe_factory(pid: int, *, game_dir: Path | None = None) -> FakeVxAceLiveProbe:
            if self.live_probe_error is not None:
                raise self.live_probe_error
            probe = FakeVxAceLiveProbe(
                pid,
                game_dir=game_dir,
                overview_override=self.live_overview_override,
                overview_error=self.live_overview_error,
            )
            self.created_live_probes.append(probe)
            return probe

        self.live_process_finder = fake_process_finder
        self.live_probe_factory = fake_live_probe_factory

        self.doctor_calls: list[tuple[Path, str | None, bool]] = []
        self.doctor_override: dict | None = None
        self.doctor_error: Exception | None = None

        def fake_doctor_runner(
            game_dir: Path | str,
            *,
            save_name: str | None = None,
            include_live: bool = True,
        ) -> dict:
            self.doctor_calls.append((Path(game_dir), save_name, include_live))
            if self.doctor_error is not None:
                raise self.doctor_error
            if self.doctor_override is not None:
                return dict(self.doctor_override)
            from jizai_rpg.vxace_doctor import run_vxace_doctor

            return run_vxace_doctor(
                game_dir,
                save_name=save_name,
                include_live=include_live,
                process_probe=lambda **_kw: [],
            )

        self.doctor_runner = fake_doctor_runner

        # 合成 MZ / MV / Unknown 目录夹具（纯文件，无真实二进制）
        self.mz_dir = self.root / "mz_game"
        (self.mz_dir / "data").mkdir(parents=True)
        (self.mz_dir / "js").mkdir(parents=True)
        (self.mz_dir / "save").mkdir(parents=True)
        (self.mz_dir / "data" / "System.json").write_text(
            json.dumps({"gameTitle": "星辰物语MZ"}, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.mz_dir / "js" / "rmmz_core.js").write_text("// mz core\n", encoding="utf-8")
        (self.mz_dir / "save" / "file1.rmmzsave").write_text("save1", encoding="utf-8")
        (self.mz_dir / "save" / "file2.rmmzsave").write_text("save2", encoding="utf-8")
        (self.mz_dir / "save" / "config.rmmzsave").write_text("cfg", encoding="utf-8")
        (self.mz_dir / "save" / "global.rmmzsave").write_text("glb", encoding="utf-8")
        (self.mz_dir / "Game.exe").write_bytes(b"MZ_FAKE")
        (self.mz_dir / "Launcher.exe").write_bytes(b"MZ_ALT")
        (self.mz_dir / "unins000.exe").write_bytes(b"UNINS")
        (self.mz_dir / "notification_helper.exe").write_bytes(b"NOTIF")
        (self.mz_dir / "crash_handler.exe").write_bytes(b"CRASH")

        self.mv_dir = self.root / "mv_www_game"
        (self.mv_dir / "www" / "data").mkdir(parents=True)
        (self.mv_dir / "www" / "save").mkdir(parents=True)
        (self.mv_dir / "www" / "data" / "System.json").write_text(
            json.dumps({"gameTitle": "绯红纪元MV"}, ensure_ascii=False),
            encoding="utf-8-sig",
        )
        (self.mv_dir / "www" / "save" / "file1.rpgsave").write_text("mv1", encoding="utf-8")
        (self.mv_dir / "www" / "save" / "global.rpgsave").write_text("glb", encoding="utf-8")
        (self.mv_dir / "Game.exe").write_bytes(b"MV_FAKE")

        self.mv_flat_dir = self.root / "mv_flat_game"
        (self.mv_flat_dir / "data").mkdir(parents=True)
        (self.mv_flat_dir / "js").mkdir(parents=True)
        (self.mv_flat_dir / "save").mkdir(parents=True)
        (self.mv_flat_dir / "data" / "System.json").write_text(
            json.dumps({"gameTitle": "平铺MV工程"}, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.mv_flat_dir / "js" / "rpg_core.js").write_text("// mv core\n", encoding="utf-8")
        (self.mv_flat_dir / "save" / "file1.rpgsave").write_text("mv_flat", encoding="utf-8")
        (self.mv_flat_dir / "save" / "config.rpgsave").write_text("cfg", encoding="utf-8")
        (self.mv_flat_dir / "RPGApp.exe").write_bytes(b"MV_FLAT")

        self.unknown_dir = self.root / "unknown_dir"
        self.unknown_dir.mkdir(parents=True)
        (self.unknown_dir / "readme.txt").write_text("not a game", encoding="utf-8")

        self.engine = JizaiEngine(
            home=self.root / "jizai_home",
            load_plugins=False,
            drivers=[],
        )
        self.addCleanup(self.engine.close)
        self.engine.list_windows = Mock(return_value=[])
        self.engine.discover_cdp_targets = Mock(
            return_value=[
                {"reason_code": "port_timeout", "port": 9222},
                {
                    "type": "page",
                    "title": "Remote Evil",
                    "webSocketDebuggerUrl": "ws://evil.invalid:9222/devtools/page/bad",
                },
                {
                    "type": "service_worker",
                    "title": "Worker",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/worker/1",
                },
                {
                    "type": "page",
                    "title": "RPG Maker MZ Game",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/game1",
                },
            ]
        )

        attach_to_engine(
            self.engine,
            cdp_eval_factory=self.cdp_factory,
            process_launcher=self.process_launcher,
            vxace_live_probe_factory=self.live_probe_factory,
            vxace_process_finder=self.live_process_finder,
            vxace_doctor_runner=self.doctor_runner,
        )
        with patch("jizaihou.bridges.web_ui._BUILTIN_UI_PLUGINS", ()):
            self.ui = JizaiWebWorkbench(
                self.engine,
                token=self.ADMIN_TOKEN,
                read_only_token=self.READER_TOKEN,
            ).start()
        self.addCleanup(self.ui.stop)

    # ------------------------------------------------------------------
    # HTTP 辅助方法（零 ResourceWarning）
    # ------------------------------------------------------------------

    def raw_request(
        self,
        path: str,
        method: str = "GET",
        raw_body: bytes | None = None,
        *,
        headers: dict[str, str] | None = None,
        token: str | None = ADMIN_TOKEN,
    ) -> tuple[int, dict]:
        req_headers: dict[str, str] = {}
        if token is not None:
            req_headers["Authorization"] = f"Bearer {token}"
        if raw_body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        if headers:
            req_headers.update(headers)
        with closing(http.client.HTTPConnection(self.ui.host, self.ui.port, timeout=3)) as conn:
            conn.request(method, path, body=raw_body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
        return resp.status, json.loads(data.decode("utf-8")) if data else {}

    def api(
        self,
        path: str,
        method: str = "GET",
        body: dict | None = None,
        *,
        headers: dict[str, str] | None = None,
        token: str | None = ADMIN_TOKEN,
    ) -> tuple[int, dict]:
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        return self.raw_request(path, method, raw, headers=headers, token=token)

    def arm_headers(self, *, scope: str = "all", ttl_sec: int = 60) -> dict[str, str]:
        code, payload = self.api("/api/rpg/arm", "POST", {"scope": scope, "ttl_sec": ttl_sec})
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["armed"])
        self.assertIn("arm_token", payload)
        return {"X-Jizai-Arm": payload["arm_token"]}

    # ------------------------------------------------------------------
    # 1. 导出常量、hooks 注册与 manifest 暴露
    # ------------------------------------------------------------------

    def test_exports_and_manifest_routes(self) -> None:
        self.assertEqual(PLUGIN_NAME, "rpg_studio")
        self.assertEqual(UI_PLUGIN_DIR.name, "ui_plugin")
        self.assertEqual(len(_ALL_RPG_ROUTES), 32)

        code, manifest = self.api("/api/ui/manifest")
        self.assertEqual(code, 200)
        route_pairs = {(item["method"], item["path"]) for item in manifest["api_routes"]}
        rpg_routes = {
            (item["method"], item["path"])
            for item in manifest["api_routes"]
            if item["path"].startswith("/api/rpg/")
        }
        self.assertEqual(len(rpg_routes), 32)
        for method, path in _ALL_RPG_ROUTES:
            self.assertIn((method, path), route_pairs)

    # ------------------------------------------------------------------
    # 2. 安全门控：401 / Host-Origin 403 / 只读角色 403 / 未布防 403 / 非法体 400
    # ------------------------------------------------------------------

    def test_auth_401_and_host_origin_403(self) -> None:
        for path, method in (
            ("/api/rpg/status", "GET"),
            ("/api/rpg/library", "GET"),
            ("/api/rpg/library/remove", "POST"),
            ("/api/rpg/detect", "POST"),
            ("/api/rpg/vxace/open", "POST"),
            ("/api/rpg/vxace/mutate", "POST"),
            ("/api/rpg/vxace/backups", "GET"),
            ("/api/rpg/vxace/restore", "POST"),
            ("/api/rpg/vxace/live", "GET"),
            ("/api/rpg/vxace/map/routes", "GET"),
            ("/api/rpg/vxace/scout", "GET"),
            ("/api/rpg/vxace/doctor", "GET"),
            ("/api/rpg/mvmz/scan", "GET"),
            ("/api/rpg/mvmz/launch", "POST"),
            ("/api/rpg/mvmz/connect", "POST"),
            ("/api/rpg/mvmz/mutate", "POST"),
            ("/api/rpg/backup/auto/status", "GET"),
            ("/api/rpg/backup/auto/config", "POST"),
            ("/api/rpg/backup/auto/run", "POST"),
            ("/api/rpg/backup/auto/restore", "POST"),
            ("/api/rpg/backup/auto/diff", "GET"),
            ("/api/rpg/status?token=" + self.ADMIN_TOKEN, "GET"),
        ):
            code, payload = self.api(path, method, {} if method == "POST" else None, token=None)
            self.assertEqual(code, 401, (path, payload))
            self.assertEqual(payload, {"error": "unauthorized"})

        code, payload = self.api("/api/rpg/status", token="wrong-token")
        self.assertEqual(code, 401)
        self.assertEqual(payload, {"error": "unauthorized"})

        for bad_headers in (
            {"Host": "evil.invalid"},
            {"Origin": "http://evil.invalid"},
            {"Origin": "null"},
            {"Host": "localhost@evil.invalid"},
            {"Origin": "http://127.0.0.1.evil.invalid"},
            {"Host": "localhost:bad"},
        ):
            code, payload = self.api("/api/rpg/status", headers=bad_headers)
            self.assertEqual(code, 403, (bad_headers, payload))
            self.assertEqual(payload, {"error": "forbidden_origin_or_host"})

        code, _ = self.api("/api/rpg/status", headers={"Origin": "http://localhost:80"})
        self.assertEqual(code, 200)

    def test_readonly_role_can_read_and_query_post_but_blocked_from_writes(self) -> None:
        # 只读角色可以调用 GET 与声明了 read_only=True 的 POST 路由
        code, status = self.api("/api/rpg/status", token=self.READER_TOKEN)
        self.assertEqual(code, 200, status)
        self.assertFalse(status["vxace"]["loaded"])

        code, opened = self.api(
            "/api/rpg/vxace/open",
            "POST",
            {"game_dir": str(self.game_dir)},
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, opened)
        self.assertEqual(opened["save_count"], 2)

        for path in (
            "/api/rpg/library",
            "/api/rpg/vxace/database?kind=items",
            "/api/rpg/vxace/save?save=Save01.rvdata2",
            "/api/rpg/vxace/switches?save=Save01.rvdata2",
            "/api/rpg/vxace/variables?save=Save01.rvdata2",
            "/api/rpg/vxace/backups",
            "/api/rpg/vxace/live",
            "/api/rpg/mvmz/scan",
            "/api/rpg/mvmz/jct",
            "/api/rpg/backup/auto/status",
        ):
            code, payload = self.api(path, token=self.READER_TOKEN)
            self.assertEqual(code, 200, (path, payload))

        # 只读令牌查询自动备份状态绝不落盘配置文件或备份目录
        self.assertFalse((self.engine.kernel.home / "rpg_auto_backup.json").exists())
        self.assertFalse((self.engine.kernel.home / "rpg_auto_backups").exists())

        code, detected = self.api(
            "/api/rpg/detect",
            "POST",
            {"game_dir": str(self.game_dir)},
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, detected)
        self.assertEqual(detected["engine"], "vxace")

        # 只读令牌调用 open / detect 绝不得污染内存库或落盘 rpg_library.json
        code, lib_ro = self.api("/api/rpg/library", token=self.READER_TOKEN)
        self.assertEqual(code, 200, lib_ro)
        self.assertEqual(lib_ro["items"], [])
        self.assertFalse((self.engine.kernel.home / "rpg_library.json").exists())

        code, diff = self.api(
            "/api/rpg/vxace/diff",
            "POST",
            {"save_a": "Save01.rvdata2", "save_b": "Save02.rvdata2"},
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, diff)
        self.assertTrue(diff["has_changes"])

        code, connected = self.api(
            "/api/rpg/mvmz/connect",
            "POST",
            {"ws_url": "ws://127.0.0.1:9222/devtools/page/1"},
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, connected)
        self.assertTrue(connected["connected"])

        code, overview = self.api("/api/rpg/mvmz/inspect?section=overview", token=self.READER_TOKEN)
        self.assertEqual(code, 200, overview)

        # 只读角色调用全部写接口一律 403
        for path in _WRITE_ROUTES:
            code, payload = self.api(path, "POST", {}, token=self.READER_TOKEN)
            self.assertEqual(code, 403, (path, payload))
            self.assertEqual(payload, {"error": "readonly_token"})

    def test_arming_required_scopes_expiry_disarm_and_no_token_leak(self) -> None:
        self.assertEqual(
            self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})[0],
            200,
        )
        self.assertEqual(
            self.api(
                "/api/rpg/mvmz/connect",
                "POST",
                {"ws_url": "ws://127.0.0.1:9222/devtools/page/1"},
            )[0],
            200,
        )

        # 未布防调全部写接口均返回 403（即使 dry_run=True）
        payloads = {
            "/api/rpg/vxace/mutate": {"save": "Save01.rvdata2", "operations": {"gold": 999}, "dry_run": True},
            "/api/rpg/vxace/wash_names": {"save": "Save01.rvdata2", "dry_run": True},
            "/api/rpg/vxace/sounds": {"updates": [{"index": 0, "mute": True}], "dry_run": True},
            "/api/rpg/vxace/restore": {
                "backup_rel_path": "Save/_versions/20260101_000000_mutate/Save01.rvdata2",
                "dry_run": True,
            },
            "/api/rpg/mvmz/mutate": {"operations": {"gold": 999}, "dry_run": True},
            "/api/rpg/mvmz/launch": {"game_dir": str(self.mz_dir), "dry_run": True},
            "/api/rpg/backup/auto/restore": {
                "game_dir": str(self.game_dir),
                "snapshot_id": "20260101_000000_manual",
                "dry_run": True,
            },
        }
        self.assertEqual(set(payloads.keys()), set(_ARMED_WRITE_ROUTES))
        for path, body in payloads.items():
            code, res = self.api(path, "POST", body)
            self.assertEqual(code, 403, (path, res))
            self.assertEqual(res, {"error": "not_armed"})

        # 支持最长 900 秒布防 TTL，超过 900 返回 400
        code, long_arm = self.api("/api/rpg/arm", "POST", {"scope": "all", "ttl_sec": 900})
        self.assertEqual(code, 200, long_arm)
        self.assertEqual(long_arm["expires_in"], 900)
        code, too_long = self.api("/api/rpg/arm", "POST", {"scope": "all", "ttl_sec": 901})
        self.assertEqual(code, 400, too_long)
        self.assertEqual(too_long, {"error": "invalid_ttl_sec"})

        # 布防 vxace 作用域
        vx_headers = self.arm_headers(scope="vxace", ttl_sec=60)
        arm_token = vx_headers["X-Jizai-Arm"]

        # /api/rpg/status 展示已布防但绝不泄露 arm_token
        code, status = self.api("/api/rpg/status")
        self.assertEqual(code, 200)
        self.assertTrue(status["armed"])
        self.assertEqual(status["arm_scope"], "vxace")
        self.assertNotIn(arm_token, json.dumps(status))

        # 错误令牌 -> 403
        code, res = self.api(
            "/api/rpg/vxace/mutate",
            "POST",
            payloads["/api/rpg/vxace/mutate"],
            headers={"X-Jizai-Arm": "wrong-arm-token"},
        )
        self.assertEqual(code, 403)
        self.assertEqual(res, {"error": "not_armed"})

        # 重复 X-Jizai-Arm 头 -> 403
        dup_headers = Message()
        dup_headers["X-Jizai-Arm"] = arm_token
        dup_headers["X-Jizai-Arm"] = arm_token
        raw_dup = json.dumps(payloads["/api/rpg/vxace/mutate"]).encode("utf-8")
        dup_headers["Content-Length"] = str(len(raw_dup))
        fake_req = SimpleNamespace(
            token_role="admin",
            headers=dup_headers,
            rfile=io.BytesIO(raw_dup),
            path="/api/rpg/vxace/mutate",
            command="POST",
        )
        mutate_handler = self.ui._routes[("POST", "/api/rpg/vxace/mutate")][1]
        with self.assertRaises(HttpJsonError) as ctx:
            mutate_handler(fake_req)
        self.assertEqual((ctx.exception.status, ctx.exception.error), (403, "not_armed"))

        # 作用域不匹配（vxace 令牌调用 mvmz 写接口）-> 403
        for mvmz_path in ("/api/rpg/mvmz/mutate", "/api/rpg/mvmz/launch"):
            code, res = self.api(
                mvmz_path,
                "POST",
                payloads[mvmz_path],
                headers=vx_headers,
            )
            self.assertEqual(code, 403, (mvmz_path, res))
            self.assertEqual(res, {"error": "arm_scope_mismatch"})

        # mvmz 令牌调用 vxace/restore 与 VX Ace 自动备份恢复 -> 403
        mvmz_headers = self.arm_headers(scope="mvmz", ttl_sec=60)
        code, res = self.api(
            "/api/rpg/vxace/restore",
            "POST",
            payloads["/api/rpg/vxace/restore"],
            headers=mvmz_headers,
        )
        self.assertEqual(code, 403)
        self.assertEqual(res, {"error": "arm_scope_mismatch"})

        code, res = self.api(
            "/api/rpg/backup/auto/restore",
            "POST",
            payloads["/api/rpg/backup/auto/restore"],
            headers=mvmz_headers,
        )
        self.assertEqual(code, 403)
        self.assertEqual(res, {"error": "arm_scope_mismatch"})

        # 重新布防 vxace 以继续后续断言，并验证 vxace 令牌不能恢复 MZ 自动备份
        vx_headers = self.arm_headers(scope="vxace", ttl_sec=60)
        code, res = self.api(
            "/api/rpg/backup/auto/restore",
            "POST",
            {
                "game_dir": str(self.mz_dir),
                "snapshot_id": "20260101_000000_manual",
                "dry_run": True,
            },
            headers=vx_headers,
        )
        self.assertEqual(code, 403)
        self.assertEqual(res, {"error": "arm_scope_mismatch"})

        # 作用域匹配调用 dry_run 成功
        code, res = self.api(
            "/api/rpg/vxace/mutate",
            "POST",
            payloads["/api/rpg/vxace/mutate"],
            headers=vx_headers,
        )
        self.assertEqual(code, 200, res)

        # 撤防后立即失效 -> 403
        code, dis = self.api("/api/rpg/disarm", "POST", {})
        self.assertEqual(code, 200)
        self.assertFalse(dis["armed"])
        code, res = self.api(
            "/api/rpg/vxace/mutate",
            "POST",
            payloads["/api/rpg/vxace/mutate"],
            headers=vx_headers,
        )
        self.assertEqual(code, 403)
        self.assertEqual(res, {"error": "not_armed"})

        # 布防过期测试 -> 403 arm_expired
        base_mono = time.monotonic()
        with patch("jizai_rpg.workbench_plugin.time.monotonic", return_value=base_mono):
            exp_headers = self.arm_headers(scope="all", ttl_sec=5)
        with patch("jizai_rpg.workbench_plugin.time.monotonic", return_value=base_mono + 10.0):
            code, res = self.api(
                "/api/rpg/vxace/mutate",
                "POST",
                payloads["/api/rpg/vxace/mutate"],
                headers=exp_headers,
            )
            self.assertEqual(code, 403)
            self.assertEqual(res, {"error": "arm_expired"})

        # 审计账本完整且不含 arm_token
        self.assertTrue(self.engine.verify_audit()["ok"])
        events = self.engine.kernel.storage.list_audit_events()
        self.assertNotIn(arm_token, json.dumps(events))

    def test_invalid_json_unknown_fields_and_bad_params_400(self) -> None:
        # 畸形 JSON / 非对象 JSON / 非有限数 NaN -> 400
        for bad_raw in (b"{not json", b"[1, 2, 3]", b'{"gold": NaN}', b'{"gold": Infinity}'):
            code, payload = self.raw_request("/api/rpg/vxace/open", "POST", bad_raw)
            self.assertEqual(code, 400, (bad_raw, payload))
            self.assertEqual(payload, {"error": "invalid_json"})

        # 超大载荷 -> 413
        code, payload = self.raw_request(
            "/api/rpg/vxace/open",
            "POST",
            b'{"game_dir":"' + (b"a" * 9000) + b'"}',
        )
        self.assertEqual(code, 413)
        self.assertEqual(payload, {"error": "payload_too_large"})

        # 全部 POST 端点拒绝未知字段 -> 400 unknown_field
        post_paths = (
            "/api/rpg/arm",
            "/api/rpg/disarm",
            "/api/rpg/library/remove",
            "/api/rpg/detect",
            "/api/rpg/vxace/open",
            "/api/rpg/vxace/diff",
            "/api/rpg/vxace/mutate",
            "/api/rpg/vxace/wash_names",
            "/api/rpg/vxace/sounds",
            "/api/rpg/vxace/restore",
            "/api/rpg/mvmz/launch",
            "/api/rpg/mvmz/connect",
            "/api/rpg/mvmz/mutate",
        )
        for path in post_paths:
            code, payload = self.api(path, "POST", {"unknown_extra_field": 1})
            self.assertEqual(code, 400, (path, payload))
            self.assertEqual(payload, {"error": "unknown_field"})

        # 未加载 VX Ace 目录前调用相关接口 -> 400 vxace_not_loaded
        for path in (
            "/api/rpg/vxace/database?kind=items",
            "/api/rpg/vxace/save?save=Save01.rvdata2",
            "/api/rpg/vxace/switches?save=Save01.rvdata2",
            "/api/rpg/vxace/variables?save=Save01.rvdata2",
            "/api/rpg/vxace/backups",
        ):
            code, payload = self.api(path)
            self.assertEqual(code, 400, (path, payload))
            self.assertEqual(payload, {"error": "vxace_not_loaded"})

        # 不存在目录 -> 404；缺 Data/ -> 400
        code, payload = self.api(
            "/api/rpg/vxace/open", "POST", {"game_dir": str(self.root / "no_such_dir")}
        )
        self.assertEqual(code, 404)
        self.assertEqual(payload, {"error": "game_dir_not_found"})

        empty_dir = self.root / "no_data_dir"
        empty_dir.mkdir()
        code, payload = self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(empty_dir)})
        self.assertEqual(code, 400)
        self.assertEqual(payload, {"error": "missing_data_dir"})

        # 打开合法目录后测查询参数越界与路径穿越
        self.assertEqual(
            self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})[0],
            200,
        )
        for bad_path in (
            "/api/rpg/vxace/database?kind=invalid",
            "/api/rpg/vxace/database?kind=items&limit=0",
            "/api/rpg/vxace/database?kind=items&limit=abc",
            "/api/rpg/vxace/save?save=../Data/System.rvdata2",
            "/api/rpg/vxace/save?save=../../secret.rvdata2",
            "/api/rpg/vxace/switches?save=Save01.rvdata2&only_on=maybe",
            "/api/rpg/vxace/variables?save=Save01.rvdata2&non_zero=2",
        ):
            code, _ = self.api(bad_path)
            self.assertEqual(code, 400, bad_path)

        # 不存在的存档 -> 404
        code, payload = self.api("/api/rpg/vxace/save?save=Save99.rvdata2")
        self.assertEqual(code, 404)
        self.assertEqual(payload, {"error": "save_not_found"})

        # 布防后测试非 bool dry_run 与非法 sounds update
        headers = self.arm_headers(scope="all")
        code, payload = self.api(
            "/api/rpg/vxace/mutate",
            "POST",
            {"save": "Save01.rvdata2", "operations": {"gold": 100}, "dry_run": "true"},
            headers=headers,
        )
        self.assertEqual(code, 400)
        self.assertEqual(payload, {"error": "invalid_dry_run"})

        code, payload = self.api(
            "/api/rpg/vxace/sounds",
            "POST",
            {"updates": [{"index": 0, "bogus": 1}]},
            headers=headers,
        )
        self.assertEqual(code, 400)
        self.assertEqual(payload, {"error": "unknown_field"})

    def test_mvmz_connect_enforces_strict_loopback(self) -> None:
        # 非回环主机一律 403 non_loopback_ws
        for non_loopback in (
            "ws://evil.invalid:9222/devtools/page/1",
            "ws://192.168.1.50:9222/devtools/page/1",
            "ws://0.0.0.0:9222/devtools/page/1",
            "ws://127.0.0.1.evil.invalid:9222/devtools/page/1",
            "ws://localhost@evil.invalid:9222/devtools/page/1",
            "ws://127.0.0.2:9222/devtools/page/1",
        ):
            code, payload = self.api("/api/rpg/mvmz/connect", "POST", {"ws_url": non_loopback})
            self.assertEqual(code, 403, (non_loopback, payload))
            self.assertEqual(payload, {"error": "non_loopback_ws"})

        # 非法 scheme / 缺端口 / 含 query / 含控制字符 / 非法 port -> 400
        for bad_body in (
            {},
            {"ws_url": "ws://127.0.0.1:9222/x", "port": 9222},
            {"ws_url": "http://127.0.0.1:9222/devtools/page/1"},
            {"ws_url": "wss://127.0.0.1:9222/devtools/page/1"},
            {"ws_url": "ws://127.0.0.1/devtools/page/1"},
            {"ws_url": "ws://127.0.0.1:9222/devtools/page/1?token=secret"},
            {"ws_url": "ws://127.0.0.1:9222/devtools/page/1#frag"},
            {"ws_url": "ws://127.0.0.1:9222/\n"},
            {"port": 0},
            {"port": 70000},
            {"port": True},
            {"port": "9222"},
        ):
            code, payload = self.api("/api/rpg/mvmz/connect", "POST", bad_body)
            self.assertEqual(code, 400, (bad_body, payload))

        # 合法回环 IPv4 / localhost / IPv6 与 port 发现均成功
        for ok_url in (
            "ws://127.0.0.1:9222/devtools/page/1",
            "ws://localhost:9222/devtools/page/2",
            "ws://[::1]:9222/devtools/page/3",
        ):
            code, payload = self.api("/api/rpg/mvmz/connect", "POST", {"ws_url": ok_url})
            self.assertEqual(code, 200, (ok_url, payload))
            self.assertTrue(payload["connected"])
            self.assertEqual(payload["ws_url"], ok_url)

        # 通过 port 发现应优先挑选回环 page 目标，忽略 remote 与 diagnostics
        code, payload = self.api("/api/rpg/mvmz/connect", "POST", {"port": 9222})
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["ws_url"], "ws://127.0.0.1:9222/devtools/page/game1")
        # 切换连接时旧会话均已关闭
        for prev in self.created_sessions[:-1]:
            self.assertTrue(prev.closed)
        self.assertFalse(self.created_sessions[-1].closed)

        # 新连接失败时返回 503 且保留当前活跃会话
        active_before = self.created_sessions[-1]
        self.fail_next_connect = True
        code, payload = self.api(
            "/api/rpg/mvmz/connect",
            "POST",
            {"ws_url": "ws://127.0.0.1:9223/devtools/page/fail"},
        )
        self.assertEqual(code, 503)
        self.assertEqual(payload, {"error": "cdp_connect_failed"})
        self.assertFalse(active_before.closed)

    # ------------------------------------------------------------------
    # 3. VX Ace 全流程读写闭环与审计校验
    # ------------------------------------------------------------------

    def test_vxace_full_read_write_audit_loop(self) -> None:
        code, opened = self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})
        self.assertEqual(code, 200, opened)
        self.assertEqual(opened["game_title"], "洁净室幻想录")
        self.assertEqual(opened["save_count"], 2)
        self.assertEqual(opened["database_stats"]["actors"], 3)
        self.assertEqual(opened["database_stats"]["skills"], 1)
        self.assertEqual(opened["database_stats"]["sounds"], 7)

        # 数据库全部 8 类查询 + 关键词与 limit
        for kind in ("actors", "classes", "items", "weapons", "armors", "skills", "maps", "sounds"):
            code, db_res = self.api(f"/api/rpg/vxace/database?kind={kind}&limit=10")
            self.assertEqual(code, 200, (kind, db_res))
            self.assertEqual(db_res["kind"], kind)
            self.assertGreaterEqual(len(db_res["items"]), 1)

        code, filtered = self.api("/api/rpg/vxace/database?kind=items&q=%E5%9B%9E%E5%A4%8D&limit=5")
        self.assertEqual(code, 200)
        self.assertEqual([it["id"] for it in filtered["items"]], [1])

        # 读取存档概览、开关与变量
        code, save1 = self.api("/api/rpg/vxace/save?save=Save01.rvdata2")
        self.assertEqual(code, 200)
        self.assertEqual(save1["gold"], 1200)
        self.assertEqual(save1["map_id"], 1)

        code, sw = self.api("/api/rpg/vxace/switches?save=Save01.rvdata2&only_on=true")
        self.assertEqual(code, 200)
        self.assertEqual([item["id"] for item in sw["items"]], [1])

        code, vr = self.api("/api/rpg/vxace/variables?save=Save01.rvdata2&non_zero=true")
        self.assertEqual(code, 200)
        self.assertEqual([item["id"] for item in vr["items"]], [1, 3])

        # Diff 对比
        code, diff = self.api(
            "/api/rpg/vxace/diff",
            "POST",
            {"save_a": "Save01.rvdata2", "save_b": "Save02.rvdata2"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(diff["gold"]["delta"], 4200)
        self.assertTrue(diff["map"]["changed"])

        # 布防后先 dry_run 预览，再真写 mutate
        headers = self.arm_headers(scope="vxace")
        mutate_ops = {
            "gold": 88888,
            "move_speed": 6,
            "through": True,
            "encounter_disabled": True,
            "switches": {"2": True, "4": True},
            "variables": {"2": 99},
            "inventory": [{"kind": "items", "item_id": 1, "count": 50}],
            "actors": [{"actor_id": 1, "level": 35, "hp": 999}],
            "teleport": {"map_id": 12, "x": 3, "y": 5},
        }
        code, preview = self.api(
            "/api/rpg/vxace/mutate",
            "POST",
            {"save": "Save01.rvdata2", "operations": mutate_ops, "dry_run": True},
            headers=headers,
        )
        self.assertEqual(code, 200, preview)
        self.assertTrue(preview["dry_run"])
        self.assertFalse(preview["applied"])
        # dry_run 未写盘
        self.assertEqual(self.api("/api/rpg/vxace/save?save=Save01.rvdata2")[1]["gold"], 1200)

        code, applied = self.api(
            "/api/rpg/vxace/mutate",
            "POST",
            {"save": "Save01.rvdata2", "operations": mutate_ops, "dry_run": False},
            headers=headers,
        )
        self.assertEqual(code, 200, applied)
        self.assertTrue(applied["applied"])
        self.assertTrue(applied["verified"])
        self.assertIsNotNone(applied["backup_path"])
        self.assertTrue(str(applied.get("backup_rel_path", "")).startswith("Save/_versions/"))

        # 读回验证所有修改落地（兼容原地 map_id 更新与 RGSS3 安全预约跨图传送两种实现）
        code, save1_after = self.api("/api/rpg/vxace/save?save=Save01.rvdata2")
        self.assertEqual(code, 200)
        self.assertEqual(save1_after["gold"], 88888)
        if save1_after["map_id"] != 12:
            self.assertEqual(save1_after["map_id"], 1)
            chunks = parse_all_chunks((self.game_dir / "Save" / "Save01.rvdata2").read_bytes())
            contents_root, sr = chunks[-1][2], chunks[-1][3]
            player_node = None
            for k_node, v_node in contents_root[1]:
                rk = resolve_link(k_node, sr)
                if isinstance(rk, tuple) and rk[0] == "SYM" and rk[1] == "player":
                    player_node = resolve_link(v_node, sr)
                    break
            self.assertIsNotNone(player_node)
            assert player_node is not None
            self.assertTrue(unwrap_bool(player_node[2].get("@transferring"), sr))
            self.assertEqual(unwrap_int(player_node[2].get("@new_map_id"), sr), 12)
            self.assertEqual(unwrap_int(player_node[2].get("@new_x"), sr), 3)
            self.assertEqual(unwrap_int(player_node[2].get("@new_y"), sr), 5)
        self.assertEqual(save1_after["player"]["move_speed"], 6)
        self.assertTrue(save1_after["player"]["through"])
        self.assertTrue(save1_after["system"]["encounter_disabled"])

        # 一键洗中文名（先 dry_run 后真写）
        code, wash_dry = self.api(
            "/api/rpg/vxace/wash_names",
            "POST",
            {"save": "Save01.rvdata2", "dry_run": True},
            headers=headers,
        )
        self.assertEqual(code, 200, wash_dry)
        self.assertFalse(wash_dry["applied"])
        self.assertGreater(wash_dry["name_updates"], 0)

        code, wash = self.api(
            "/api/rpg/vxace/wash_names",
            "POST",
            {"save": "Save01.rvdata2", "dry_run": False},
            headers=headers,
        )
        self.assertEqual(code, 200, wash)
        self.assertTrue(wash["applied"])
        self.assertTrue(str(wash.get("backup_rel_path", "")).startswith("Save/_versions/"))
        actors_after = {a["actor_id"]: a for a in self.api("/api/rpg/vxace/save?save=Save01.rvdata2")[1]["actors"]}
        self.assertEqual(actors_after[1]["name"], "路卡")
        self.assertEqual(actors_after[2]["name"], "爱丽丝")
        self.assertEqual(actors_after[1]["hp"], 999)

        # 修改系统音效（静音 0 号，调低 1 号音量）并验证 database?kind=sounds 实时刷新
        code, snd = self.api(
            "/api/rpg/vxace/sounds",
            "POST",
            {
                "updates": [
                    {"index": 0, "mute": True},
                    {"index": 1, "volume": 20},
                ],
                "dry_run": False,
            },
            headers=headers,
        )
        self.assertEqual(code, 200, snd)
        self.assertTrue(snd["applied"])
        self.assertTrue(str(snd.get("backup_rel_path", "")).startswith("Data/_versions/"))

        code, sounds_now = self.api("/api/rpg/vxace/database?kind=sounds")
        self.assertEqual(code, 200)
        self.assertTrue(sounds_now["items"][0]["muted"])
        self.assertEqual(sounds_now["items"][1]["volume"], 20)

        # 核验审计账本完整性与事件类型
        audit_check = self.engine.verify_audit()
        self.assertTrue(audit_check["ok"])
        event_types = {ev["event_type"] for ev in self.engine.kernel.storage.list_audit_events()}
        self.assertTrue(
            {"rpg_arm", "rpg_vxace_mutate", "rpg_vxace_wash_names", "rpg_vxace_sounds"}.issubset(
                event_types
            )
        )

    # ------------------------------------------------------------------
    # 4. MV/MZ CDP 全流程读写闭环与 .jct.json 校验
    # ------------------------------------------------------------------

    def test_mvmz_full_inspect_mutate_jct_and_audit_loop(self) -> None:
        # 未连接前 inspect/mutate 返回 400，但 jct 预设包可直接导出并过 jizaihou 校验和
        self.assertEqual(self.api("/api/rpg/mvmz/inspect?section=overview")[0], 400)

        code, jct = self.api("/api/rpg/mvmz/jct?app_name=star_story_mz&author=tester")
        self.assertEqual(code, 200, jct)
        self.assertEqual(jct["format_version"], "1.0")
        self.assertEqual(jct["meta"]["app_name"], "star_story_mz")
        jct_path = self.root / "exported.jct.json"
        jct_path.write_text(json.dumps(jct, ensure_ascii=False), encoding="utf-8")
        loaded = load_jct_bundle(jct_path, verify_checksum=True)
        self.assertEqual(loaded.format_version, "1.0")
        self.assertEqual(loaded.table.app_name, "star_story_mz")
        self.assertEqual(loaded.checksum, jct["checksum"])

        # 连接 MV/MZ CDP
        code, conn = self.api(
            "/api/rpg/mvmz/connect",
            "POST",
            {"ws_url": "ws://127.0.0.1:9222/devtools/page/mz1"},
        )
        self.assertEqual(code, 200, conn)
        self.assertTrue(conn["detected"])
        self.assertEqual(conn["engine"], "MZ")

        # 全部 7 个 inspect section
        for query_str in (
            "section=overview",
            "section=maps",
            "section=inventory",
            "section=actors",
            "section=switches&only_on=true&offset=0&limit=50",
            "section=variables&non_zero=true&offset=0&limit=50",
            "section=catalog&kind=items&q=%E8%8D%AF&limit=20",
        ):
            code, res = self.api(f"/api/rpg/mvmz/inspect?{query_str}")
            self.assertEqual(code, 200, (query_str, res))

        # 非法 section / catalog kind -> 400
        self.assertEqual(self.api("/api/rpg/mvmz/inspect?section=bad")[0], 400)
        self.assertEqual(self.api("/api/rpg/mvmz/inspect?section=catalog&kind=bad")[0], 400)

        # 布防后先 dry_run，再真写
        headers = self.arm_headers(scope="mvmz")
        ops = {
            "gold": 77777,
            "move_speed": 6,
            "through": True,
            "encounter_disabled": True,
            "save_enabled": True,
            "menu_enabled": True,
            "switches": {"2": True},
            "variables": {"2": 123},
            "inventory": [{"kind": "items", "item_id": 1, "count": 20}],
            "actors": [{"actor_id": 1, "level": 25, "hp": 800, "mp": 200}],
            "teleport": {"map_id": 4, "x": 6, "y": 9},
            "recover_all": True,
        }
        code, dry = self.api(
            "/api/rpg/mvmz/mutate",
            "POST",
            {"operations": ops, "dry_run": True},
            headers=headers,
        )
        self.assertEqual(code, 200, dry)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(self.runtime.gold, 1200)

        code, real = self.api(
            "/api/rpg/mvmz/mutate",
            "POST",
            {"operations": ops, "dry_run": False},
            headers=headers,
        )
        self.assertEqual(code, 200, real)
        self.assertFalse(real["dry_run"])
        self.assertGreater(real["count"], 0)

        code, after_ov = self.api("/api/rpg/mvmz/inspect?section=overview")
        self.assertEqual(code, 200)
        self.assertEqual(after_ov["gold"], 77777)
        self.assertEqual(after_ov["player"]["move_speed"], 6)
        self.assertTrue(after_ov["player"]["through"])
        self.assertTrue(after_ov["system"]["encounter_disabled"])

        self.assertTrue(self.engine.verify_audit()["ok"])
        event_types = {ev["event_type"] for ev in self.engine.kernel.storage.list_audit_events()}
        self.assertIn("rpg_mvmz_mutate", event_types)

    # ------------------------------------------------------------------
    # 5. 卸载后 404、重注册不复活旧状态、停机钩子回收
    # ------------------------------------------------------------------

    def test_unregister_404_and_reregister_clean_state(self) -> None:
        self.assertEqual(
            self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})[0],
            200,
        )
        self.ui.unregister_plugin(PLUGIN_NAME)

        for method, path in _ALL_RPG_ROUTES:
            code, payload = self.api(path, method, {} if method == "POST" else None)
            self.assertEqual(code, 404, (method, path, payload))
            self.assertEqual(payload, {"error": "api_route_not_found"})

        # 重新注册后旧 VX Ace 工作区不会复活
        self.assertTrue(
            register_rpg_plugin(
                self.ui,
                cdp_eval_factory=self.cdp_factory,
                process_launcher=self.process_launcher,
                vxace_live_probe_factory=self.live_probe_factory,
                vxace_process_finder=self.live_process_finder,
            )
        )
        code, status = self.api("/api/rpg/status")
        self.assertEqual(code, 200)
        self.assertFalse(status["vxace"]["loaded"])
        self.assertFalse(status["mvmz"]["connected"])

    # ------------------------------------------------------------------
    # 5b. 新增 7 条路由专项测试：detect / library / backups & restore / scan / launch
    # ------------------------------------------------------------------

    def test_detect_vxace_mz_mv_unknown_and_exe_candidates(self) -> None:
        # 放几个 exe 进 VX Ace 目录测排序与辅助程序过滤
        (self.game_dir / "Game.exe").write_bytes(b"VX_GAME")
        (self.game_dir / "Alt.exe").write_bytes(b"VX_ALT")
        (self.game_dir / "unins000.exe").write_bytes(b"UNINS")
        (self.game_dir / "crashpad_handler.exe").write_bytes(b"CRASH")
        (self.game_dir / "notification_helper.exe").write_bytes(b"NOTIF")

        # 1. VX Ace
        code, vx = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.game_dir)})
        self.assertEqual(code, 200, vx)
        self.assertEqual(vx["engine"], "vxace")
        self.assertEqual(vx["game_title"], "洁净室幻想录")
        self.assertEqual(vx["save_count"], 2)
        self.assertEqual(vx["exe_name"], "Game.exe")
        self.assertEqual(vx["exe_candidates"], ["Game.exe", "Alt.exe"])
        self.assertFalse(vx["has_dataex_cache"])
        self.assertIsNone(vx["dataex_size_bytes"])
        self.assertIsNone(vx["last_port"])

        # 2. MZ（跳过 config.rmmzsave / global.rmmzsave）
        code, mz = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mz_dir)})
        self.assertEqual(code, 200, mz)
        self.assertEqual(mz["engine"], "mz")
        self.assertEqual(mz["game_title"], "星辰物语MZ")
        self.assertEqual(mz["save_count"], 2)
        self.assertEqual([s["name"] for s in mz["saves"]], ["file1.rmmzsave", "file2.rmmzsave"])
        self.assertEqual(mz["exe_name"], "Game.exe")
        self.assertEqual(mz["exe_candidates"], ["Game.exe", "Launcher.exe"])

        # 3. MV (www/ 结构)
        code, mv = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mv_dir)})
        self.assertEqual(code, 200, mv)
        self.assertEqual(mv["engine"], "mv")
        self.assertEqual(mv["game_title"], "绯红纪元MV")
        self.assertEqual(mv["save_count"], 1)
        self.assertEqual(mv["exe_name"], "Game.exe")

        # 4. MV (平铺 data/ + js/rpg_core.js 结构)
        code, mvf = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mv_flat_dir)})
        self.assertEqual(code, 200, mvf)
        self.assertEqual(mvf["engine"], "mv")
        self.assertEqual(mvf["game_title"], "平铺MV工程")
        self.assertEqual(mvf["save_count"], 1)
        self.assertEqual(mvf["exe_name"], "RPGApp.exe")

        # 5. Unknown 目录不自动入库
        code, unk = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.unknown_dir)})
        self.assertEqual(code, 200, unk)
        self.assertEqual(unk["engine"], "unknown")
        self.assertEqual(unk["save_count"], 0)
        self.assertEqual(unk["exe_candidates"], [])

        # 6. 目录不存在 -> 404
        code, missing = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.root / "no_dir")})
        self.assertEqual(code, 404)
        self.assertEqual(missing, {"error": "game_dir_not_found"})

        # 验证 library 中只有已知引擎的 4 项，不含 unknown_dir
        code, lib = self.api("/api/rpg/library")
        self.assertEqual(code, 200, lib)
        lib_dirs = {item["game_dir"] for item in lib["items"]}
        self.assertEqual(len(lib["items"]), 4)
        self.assertNotIn(str(self.unknown_dir.resolve()), lib_dirs)

    def test_library_persistence_remove_audit_and_memory_fallback(self) -> None:
        # 初始库为空
        code, lib0 = self.api("/api/rpg/library")
        self.assertEqual(code, 200)
        self.assertEqual(lib0["items"], [])

        # detect 与 vxace/open 触发落盘 rpg_library.json
        self.assertEqual(self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mz_dir)})[0], 200)
        self.assertEqual(self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})[0], 200)

        lib_file = self.engine.kernel.home / "rpg_library.json"
        self.assertTrue(lib_file.is_file())
        saved_json = json.loads(lib_file.read_text(encoding="utf-8"))
        self.assertEqual(len(saved_json["items"]), 2)
        allowed_keys = {"game_dir", "engine", "title", "exe_name", "last_port", "last_opened"}
        for rec in saved_json["items"]:
            self.assertEqual(set(rec.keys()), allowed_keys)
        # 绝不泄露任何鉴权 token
        raw_lib_text = lib_file.read_text(encoding="utf-8")
        self.assertNotIn(self.ADMIN_TOKEN, raw_lib_text)
        self.assertNotIn(self.READER_TOKEN, raw_lib_text)

        # 移除其中一项并写审计
        code, rm = self.api("/api/rpg/library/remove", "POST", {"game_dir": str(self.mz_dir)})
        self.assertEqual(code, 200, rm)
        self.assertTrue(rm["removed"])
        self.assertEqual(len(rm["items"]), 1)
        self.assertEqual(rm["items"][0]["engine"], "vxace")

        # 再次移除不存在项返回 removed=False
        code, rm2 = self.api("/api/rpg/library/remove", "POST", {"game_dir": str(self.mz_dir)})
        self.assertEqual(code, 200)
        self.assertFalse(rm2["removed"])

        # 重注册插件应从 rpg_library.json 恢复已有列表
        self.ui.unregister_plugin(PLUGIN_NAME)
        self.assertTrue(
            register_rpg_plugin(
                self.ui,
                cdp_eval_factory=self.cdp_factory,
                process_launcher=self.process_launcher,
            )
        )
        code, reloaded = self.api("/api/rpg/library")
        self.assertEqual(code, 200)
        self.assertEqual(len(reloaded["items"]), 1)
        self.assertEqual(reloaded["items"][0]["game_dir"], str(self.game_dir.resolve()))

        self.assertTrue(self.engine.verify_audit()["ok"])
        event_types = {ev["event_type"] for ev in self.engine.kernel.storage.list_audit_events()}
        self.assertIn("rpg_library_remove", event_types)

        # 无 engine.home / kernel.home 时退化为纯内存库，不向 cwd 落盘
        mem_routes: dict[tuple[str, str], Callable] = {}
        mem_wb = SimpleNamespace(
            engine=SimpleNamespace(audit_ledger=None),
            plugins_disabled=False,
            _disabled=set(),
            register_api_route=lambda m, p, h, **_kw: mem_routes.__setitem__((m, p), h),
            register_stop_hook=lambda _cb, **_kw: None,
        )
        self.assertTrue(register_rpg_plugin(mem_wb, process_launcher=self.process_launcher))
        detect_h = mem_routes[("POST", "/api/rpg/detect")]
        lib_h = mem_routes[("GET", "/api/rpg/library")]
        raw_body = json.dumps({"game_dir": str(self.mz_dir)}).encode("utf-8")
        hdrs = Message()
        hdrs["Content-Length"] = str(len(raw_body))
        detect_h(SimpleNamespace(token_role="admin", headers=hdrs, rfile=io.BytesIO(raw_body), path="/api/rpg/detect"))
        mem_lib = lib_h(SimpleNamespace(token_role="admin", headers=Message(), path="/api/rpg/library"))
        self.assertEqual(len(mem_lib["items"]), 1)
        self.assertEqual(mem_lib["items"][0]["engine"], "mz")

    def test_expected_workspace_all_vx_writes(self):
        self.assertEqual(self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})[0], 200)
        headers = self.arm_headers(scope="vxace")
        for route, body in [
            ("mutate", {"save": "Save01.rvdata2", "operations": {"gold": 999}}),
            ("wash_names", {"save": "Save01.rvdata2"}),
            ("sounds", {"updates": [{"index": 0, "mute": True}]}),
            ("restore", {"backup_rel_path": "missing"}),
        ]:
            with self.subTest(route=route):
                body["expected_game_dir"] = str(self.root / "other")
                self.assertEqual(self.api("/api/rpg/vxace/" + route, "POST", body, headers=headers),
                                 (409, {"error": "workspace_mismatch"}))
        self.assertEqual(self.api("/api/rpg/vxace/backups")[1]["items"], [])

    def test_sound_backup_paths_restore_both(self):
        dx = self.game_dir / "Data" / "DataEx.rvdata2"
        se = RubyObject("RPG::SE", {"@name": "Click", "@volume": 80})
        dx.write_bytes(dump_marshal_chunks([{RubySymbol("system"): RubyObject("RPG::System", {"@sounds": [se]})}]))
        originals = {p: p.read_bytes() for p in (dx, dx.with_name("System.rvdata2"))}
        self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})
        headers = self.arm_headers(scope="vxace")
        code, result = self.api("/api/rpg/vxace/sounds", "POST",
                                {"expected_game_dir": str(self.game_dir), "updates": [{"index": 0, "mute": True}]},
                                headers=headers)
        self.assertEqual(code, 200, result)
        self.assertEqual(len(result["backup_rel_paths"]), 2)
        for rel in result["backup_rel_paths"]:
            self.assertEqual(self.api("/api/rpg/vxace/restore", "POST", {"backup_rel_path": rel}, headers=headers)[0], 200)
        for path, data in originals.items():
            self.assertEqual(path.read_bytes(), data)

    def test_sound_transaction_and_compensation_failure(self):
        from jizai_rpg.vxace import _atomic_write_bytes
        dx = self.game_dir / "Data" / "DataEx.rvdata2"
        se = RubyObject("RPG::SE", {"@name": "Click", "@volume": 80})
        dx.write_bytes(dump_marshal_chunks([{RubySymbol("system"): RubyObject("RPG::System", {"@sounds": [se]})}]))
        originals = {p: p.read_bytes() for p in (dx, dx.with_name("System.rvdata2"))}
        self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})
        headers = self.arm_headers(scope="vxace")
        _, sound = self.api("/api/rpg/vxace/sounds", "POST",
                            {"updates": [{"index": 0, "mute": True}]}, headers=headers)
        paths = sound["backup_rel_paths"]
        body = {"expected_game_dir": str(self.game_dir), "backup_rel_paths": paths}
        route = "/api/rpg/vxace/restore"
        for bad in ([], paths[0], [None], paths[:1] * 2):
            self.assertEqual(self.api(route, "POST", {"backup_rel_paths": bad}, headers=headers)[0], 400)
        self.assertEqual(self.api(route, "POST", {**body, "backup_rel_path": paths[0]}, headers=headers)[0], 400)
        self.assertEqual(self.api(route, "POST", {**body, "expected_game_dir": str(self.root)}, headers=headers)[0], 409)

        dx_resolved = dx.resolve()
        originals_resolved = {p.resolve(): data for p, data in originals.items()}

        def fail_replacement_and_rollback(path, data):
            resolved = Path(path).resolve()
            if resolved == dx_resolved or data != originals_resolved[resolved]:
                raise OSError("locked")
            _atomic_write_bytes(path, data)

        with patch("jizai_rpg.vxace._atomic_write_bytes", side_effect=fail_replacement_and_rollback):
            code, failed = self.api(route, "POST", body, headers=headers)
        self.assertEqual(code, 200, failed)
        self.assertTrue(failed["partial"])
        self.assertFalse(failed["rolled_back"])
        self.assertEqual(failed["rollback_failed_paths"], paths[:1])
        self.assertEqual(len(failed["pre_restore_rel_paths"]), 2)
        code, restored = self.api(route, "POST", body, headers=headers)
        self.assertEqual(code, 200, restored)
        self.assertTrue(restored["restored"])
        self.assertEqual(len(restored["pre_restore_rel_paths"]), 2)
        for path, data in originals.items():
            self.assertEqual(path.read_bytes(), data)
        events = [ev["payload"] for ev in self.engine.kernel.storage.list_audit_events()
                  if ev["event_type"] == "rpg_vxace_restore"]
        self.assertTrue(any(ev.get("partial") for ev in events))

    def test_library_load_failure_blocks_overwrite_until_recovered(self):
        lib = self.engine.kernel.home / "rpg_library.json"
        self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mz_dir)})
        good = lib.read_bytes()
        self.ui.unregister_plugin(PLUGIN_NAME)
        lib.write_bytes(b"{broken")
        register_rpg_plugin(self.ui, cdp_eval_factory=self.cdp_factory, process_launcher=self.process_launcher)
        self.assertTrue(self.api("/api/rpg/library")[1]["library_load_failed"])
        for route in ("detect", "vxace/open"):
            code, res = self.api("/api/rpg/" + route, "POST", {"game_dir": str(self.game_dir)})
            self.assertEqual(code, 200, res)
            self.assertFalse(res["persisted"])
            self.assertTrue(res["library_load_failed"])
        code, err = self.api("/api/rpg/library/remove", "POST", {"game_dir": str(self.mz_dir)})
        self.assertEqual((code, err["error"]), (503, "library_load_failed"))
        self.assertEqual(lib.read_bytes(), b"{broken")
        lib.write_bytes(good)
        res = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.game_dir)})[1]
        self.assertTrue(res["persisted"])
        self.assertEqual(len(json.loads(lib.read_bytes())["items"]), 2)
        self.assertFalse(self.api("/api/rpg/library")[1].get("library_load_failed"))

    def test_unreadable_existing_library_requires_successful_reload(self):
        lib = self.engine.kernel.home / "rpg_library.json"
        self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mz_dir)})
        good = lib.read_bytes()
        self.ui.unregister_plugin(PLUGIN_NAME)
        original = Path.read_text

        def unreadable(path, *args, **kwargs):
            if path == lib:
                raise PermissionError("locked")
            return original(path, *args, **kwargs)

        body = {"game_dir": str(self.game_dir)}
        with patch.object(Path, "read_text", unreadable):
            register_rpg_plugin(self.ui, cdp_eval_factory=self.cdp_factory)
            self.assertFalse(self.api("/api/rpg/detect", "POST", body)[1]["persisted"])
            self.assertEqual(lib.read_bytes(), good)
        lib.unlink()
        self.assertFalse(self.api("/api/rpg/detect", "POST", body)[1]["persisted"])
        self.assertFalse(lib.exists())
        lib.write_bytes(good)
        self.assertTrue(self.api("/api/rpg/detect", "POST", body)[1]["persisted"])
        self.assertEqual(len(json.loads(lib.read_bytes())["items"]), 2)

    def test_stop_hook_retries_failed_close(self):
        self.ui.unregister_plugin(PLUGIN_NAME)
        with patch.object(self.ui, "register_stop_hook", wraps=self.ui.register_stop_hook) as register:
            register_rpg_plugin(self.ui, cdp_eval_factory=self.cdp_factory)
            stop = register.call_args.args[0]
        code, res = self.api("/api/rpg/mvmz/connect", "POST", {"ws_url": "ws://127.0.0.1:9222/devtools/page/mz1"})
        self.assertEqual(code, 200, res)
        session = self.created_sessions[-1]
        with patch.object(session, "close", side_effect=OSError("busy")):
            with self.assertLogs("jizai_rpg.workbench_plugin", level="WARNING"):
                stop()
        self.assertFalse(session.closed)
        stop()
        stop()
        self.assertTrue(session.closed)
        self.assertEqual(session.close_count, 1)

    def test_audit_partial_item_clamp(self):
        from jizai_rpg.mvmz import MvMzError
        self.api("/api/rpg/mvmz/connect", "POST", {"ws_url": "ws://127.0.0.1:9222/devtools/page/mz1"})
        ops = {"inventory": [{"kind": "items", "item_id": 1, "count": 500}], "recover_all": True}
        with patch("jizai_rpg.mvmz.MvMzCdpAdapter.recover_all", side_effect=MvMzError("failed")):
            code, result = self.api("/api/rpg/mvmz/mutate", "POST", {"operations": ops},
                                    headers=self.arm_headers(scope="mvmz"))
        self.assertEqual(code, 200, result)
        event = next(e["payload"] for e in self.engine.kernel.storage.list_audit_events()
                     if e["event_type"] == "rpg_mvmz_mutate")
        self.assertEqual(event["applied"], result["applied"])
        actual = event["applied"][0]["result"]
        self.assertEqual((actual["requested"], actual["after"], actual["delta"], actual["clamped"]),
                         (500, 99, 94, True))
        self.assertEqual(event["failed"]["op"], "recover_all")
        self.assertTrue(self.engine.verify_audit()["ok"])

    def test_library_failed_persistence_preserves_memory(self):
        body = {"game_dir": str(self.game_dir)}
        with patch("jizai_rpg.workbench_plugin._save_library_file", side_effect=OSError("full")):
            self.assertFalse(self.api("/api/rpg/detect", "POST", body)[1]["persisted"])
            self.assertEqual(self.api("/api/rpg/library")[1]["items"], [])
        self.api("/api/rpg/detect", "POST", body)
        with patch("jizai_rpg.workbench_plugin._save_library_file", side_effect=OSError("full")):
            self.assertEqual(self.api("/api/rpg/library/remove", "POST", body),
                             (500, {"error": "library_persist_failed"}))
        self.assertEqual(len(self.api("/api/rpg/library")[1]["items"]), 1)

    def test_mvmz_partial_failure_audited(self):
        from jizai_rpg.mvmz import MvMzError
        self.api("/api/rpg/mvmz/connect", "POST", {"ws_url": "ws://127.0.0.1:9222/devtools/page/mz1"})
        headers = self.arm_headers(scope="mvmz")
        with patch("jizai_rpg.mvmz.MvMzCdpAdapter.set_move_speed", side_effect=MvMzError("failed")):
            code, result = self.api("/api/rpg/mvmz/mutate", "POST",
                                    {"operations": {"gold": 555, "move_speed": 5}}, headers=headers)
        self.assertEqual(code, 200, result)
        self.assertTrue(result["partial"])
        events = [ev for ev in self.engine.kernel.storage.list_audit_events() if ev["event_type"] == "rpg_mvmz_mutate"]
        self.assertEqual(len(events), 1)
        self.assertIn("set_gold", str(events[0]))
        self.assertIn("set_move_speed", str(events[0]))
        self.assertTrue(self.engine.verify_audit()["ok"])

    def test_vxace_backups_and_restore_end_to_end(self) -> None:
        self.assertEqual(self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})[0], 200)
        vx_headers = self.arm_headers(scope="vxace")

        # 初始无备份
        code, empty_bks = self.api("/api/rpg/vxace/backups")
        self.assertEqual(code, 200)
        self.assertEqual(empty_bks["items"], [])

        # 修改存档并获取 backup_rel_path
        code, mut = self.api(
            "/api/rpg/vxace/mutate",
            "POST",
            {"save": "Save01.rvdata2", "operations": {"gold": 77777}, "dry_run": False},
            headers=vx_headers,
        )
        self.assertEqual(code, 200, mut)
        save_bak_rel = mut["backup_rel_path"]
        self.assertTrue(save_bak_rel.startswith("Save/_versions/"))
        self.assertEqual(self.api("/api/rpg/vxace/save?save=Save01.rvdata2")[1]["gold"], 77777)

        # GET /api/rpg/vxace/backups 可查到该备份
        code, bks = self.api("/api/rpg/vxace/backups")
        self.assertEqual(code, 200, bks)
        self.assertIn(save_bak_rel, [b["backup_rel_path"] for b in bks["items"]])

        # 异常路径 400 / 不存在 404 / 损坏备份 400 restore_failed
        code, err = self.api(
            "/api/rpg/vxace/restore",
            "POST",
            {"backup_rel_path": "../Save01.rvdata2"},
            headers=vx_headers,
        )
        self.assertEqual(code, 400)
        self.assertEqual(err, {"error": "invalid_backup_path"})

        code, err = self.api(
            "/api/rpg/vxace/restore",
            "POST",
            {"backup_rel_path": "Save/_versions/20990101_000000_none/Save01.rvdata2"},
            headers=vx_headers,
        )
        self.assertEqual(code, 404)
        self.assertEqual(err, {"error": "backup_not_found"})

        bad_bak = self.game_dir / "Save" / "_versions" / "20260101_000000_bad" / "Save01.rvdata2"
        bad_bak.parent.mkdir(parents=True, exist_ok=True)
        bad_bak.write_bytes(b"NOT_MARSHAL")
        code, err = self.api(
            "/api/rpg/vxace/restore",
            "POST",
            {"backup_rel_path": "Save/_versions/20260101_000000_bad/Save01.rvdata2"},
            headers=vx_headers,
        )
        self.assertEqual(code, 400)
        self.assertEqual(err, {"error": "restore_failed"})

        # dry_run 预览恢复不写盘
        code, dry = self.api(
            "/api/rpg/vxace/restore",
            "POST",
            {"backup_rel_path": save_bak_rel, "dry_run": True},
            headers=vx_headers,
        )
        self.assertEqual(code, 200, dry)
        self.assertFalse(dry["restored"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(self.api("/api/rpg/vxace/save?save=Save01.rvdata2")[1]["gold"], 77777)

        # 正式恢复 Save01.rvdata2 -> 金币恢复回 1200 且自动留底 pre_restore
        code, restored = self.api(
            "/api/rpg/vxace/restore",
            "POST",
            {"backup_rel_path": save_bak_rel, "dry_run": False},
            headers=vx_headers,
        )
        self.assertEqual(code, 200, restored)
        self.assertTrue(restored["restored"])
        self.assertTrue(str(restored.get("pre_restore_rel_path", "")).startswith("Save/_versions/"))
        self.assertEqual(self.api("/api/rpg/vxace/save?save=Save01.rvdata2")[1]["gold"], 1200)

        # 恢复 Data/System.rvdata2 备份时清空 vxace_db_cache
        code, snd = self.api(
            "/api/rpg/vxace/sounds",
            "POST",
            {"updates": [{"index": 0, "mute": True}], "dry_run": False},
            headers=vx_headers,
        )
        self.assertEqual(code, 200, snd)
        data_bak_rel = snd["backup_rel_path"]
        self.assertTrue(data_bak_rel.startswith("Data/_versions/"))
        self.assertTrue(self.api("/api/rpg/vxace/database?kind=sounds")[1]["items"][0]["muted"])

        code, restored_data = self.api(
            "/api/rpg/vxace/restore",
            "POST",
            {"backup_rel_path": data_bak_rel, "dry_run": False},
            headers=vx_headers,
        )
        self.assertEqual(code, 200, restored_data)
        self.assertEqual(restored_data["scope"], "data")
        self.assertTrue(restored_data["restored"])
        self.assertFalse(self.api("/api/rpg/vxace/database?kind=sounds")[1]["items"][0]["muted"])

        self.assertTrue(self.engine.verify_audit()["ok"])
        event_types = {ev["event_type"] for ev in self.engine.kernel.storage.list_audit_events()}
        self.assertIn("rpg_vxace_restore", event_types)

    def test_mvmz_scan_filters_prioritizes_and_handles_unavailable(self) -> None:
        self.engine.discover_cdp_targets = Mock(
            return_value=[
                {"reason_code": "port_timeout", "port": 9222},
                {
                    "type": "page",
                    "title": "Evil Remote",
                    "url": "http://evil.invalid/index.html",
                    "webSocketDebuggerUrl": "ws://evil.invalid:9222/devtools/page/evil",
                },
                {
                    "type": "background_page",
                    "title": "BG Ext",
                    "url": "chrome-extension://abc/_generated_background_page.html",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/bg1",
                },
                {
                    "type": "page",
                    "title": "CryptoTokenExtension",
                    "url": "chrome-extension://xyz/main.html",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/ext",
                },
                {
                    "type": "page",
                    "title": "DevTools Inspector",
                    "url": "devtools://devtools/bundled/inspector.html",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/dt1",
                },
                {
                    "type": "page",
                    "title": "Chrome Settings",
                    "url": "chrome://settings/",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/ch1",
                },
                {
                    "type": "page",
                    "title": "Edge New Tab",
                    "url": "edge://newtab/",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/ed1",
                },
                {
                    "type": "service_worker",
                    "title": "SW",
                    "url": "file:///sw.js",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/worker/sw1",
                },
                {
                    "type": "page",
                    "title": "Other Page",
                    "url": "http://127.0.0.1:9222/app.html",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/p1",
                },
                {
                    "type": "page",
                    "title": "Star Story MZ",
                    "url": "file:///game/index.html",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:19222/devtools/page/game0",
                },
            ]
        )

        with patch(
            "jizai_rpg.workbench_plugin._probe_open_loopback_ports",
            side_effect=lambda ps, **_kw: list(ps),
        ):
            code, scan = self.api("/api/rpg/mvmz/scan")
            self.assertEqual(code, 200, scan)
            self.assertEqual(scan["ports_scanned"], [9222, 9223, 9229, 19222, 19223, 19229])
            self.assertEqual(len(scan["targets"]), 3)
            self.assertEqual([t["priority"] for t in scan["targets"]], [0, 1, 2])
            self.assertEqual(scan["targets"][0]["title"], "Star Story MZ")
            self.assertEqual(scan["targets"][0]["port"], 19222)
            self.assertEqual(scan["targets"][1]["title"], "Other Page")
            self.assertEqual(scan["targets"][2]["type"], "service_worker")
            urls = [t["url"] for t in scan["targets"]]
            self.assertFalse(any(u.startswith(("devtools://", "chrome://", "edge://")) for u in urls))

            # 指定 ports 查询参数
            code, custom = self.api("/api/rpg/mvmz/scan?ports=19222,9222,19222")
            self.assertEqual(code, 200, custom)
            self.assertEqual(custom["ports_scanned"], [19222, 9222])

        # 非法 ports 参数 -> 400
        for bad_ports in (
            "0",
            "65536",
            "abc",
            "9222,",
            ",".join(str(9200 + i) for i in range(17)),
        ):
            code, err = self.api(f"/api/rpg/mvmz/scan?ports={bad_ports}")
            self.assertEqual(code, 400, (bad_ports, err))
            self.assertEqual(err, {"error": "invalid_ports"})

        # discover_cdp_targets 不可用时温和降级返回 warning 而不报错崩溃
        self.engine.discover_cdp_targets = None
        code, unavail = self.api("/api/rpg/mvmz/scan?ports=19222")
        self.assertEqual(code, 200, unavail)
        self.assertEqual(unavail["targets"], [])
        self.assertEqual(unavail["warning"], "cdp_discovery_unavailable")

    def test_mvmz_launch_dry_run_real_launch_validation_and_library_port(self) -> None:
        mvmz_headers = self.arm_headers(scope="mvmz")

        # 非 MV/MZ 目录与不存在目录拦截
        code, err = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": str(self.game_dir), "dry_run": True},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 400)
        self.assertEqual(err, {"error": "not_mvmz_game_dir"})

        code, err = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": str(self.root / "missing_mz"), "dry_run": True},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 404)
        self.assertEqual(err, {"error": "game_dir_not_found"})

        # 非法 exe_name / 不存在 exe / 非法 port 拦截
        for bad_exe in ("../cmd.exe", "sub/Game.exe", "Game.bat", ".exe", "Game\x00.exe"):
            code, err = self.api(
                "/api/rpg/mvmz/launch",
                "POST",
                {"game_dir": str(self.mz_dir), "exe_name": bad_exe, "dry_run": True},
                headers=mvmz_headers,
            )
            self.assertEqual(code, 400, (bad_exe, err))
            self.assertEqual(err, {"error": "invalid_exe_name"})

        code, err = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": str(self.mz_dir), "exe_name": "Missing.exe", "dry_run": True},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 404)
        self.assertEqual(err, {"error": "exe_not_found"})

        for bad_port in (80, 1023, 65536, True, "19222"):
            code, err = self.api(
                "/api/rpg/mvmz/launch",
                "POST",
                {"game_dir": str(self.mz_dir), "port": bad_port, "dry_run": True},
                headers=mvmz_headers,
            )
            self.assertEqual(code, 400, (bad_port, err))
            self.assertEqual(err, {"error": "invalid_port"})

        # 1. dry_run=True 自动选空闲端口，不启动真实进程，但校验官方 NW.js 参数
        code, dry = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": str(self.mz_dir), "dry_run": True},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 200, dry)
        self.assertFalse(dry["launched"])
        self.assertTrue(dry["dry_run"])
        self.assertIsNone(dry["pid"])
        self.assertTrue(19222 <= dry["port"] <= 19299)
        self.assertEqual(dry["exe_name"], "Game.exe")
        self.assertEqual(dry["engine"], "mz")
        self.assertEqual(
            dry["args"],
            [
                str((self.mz_dir / "Game.exe").resolve()),
                f"--remote-debugging-port={dry['port']}",
                "--remote-debugging-address=127.0.0.1",
            ],
        )
        self.assertEqual(self.launched_processes, [])

        # 2. dry_run=False 真实调用注入的 process_launcher，更新 rpg_library.json 的 last_port
        code, launched = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": str(self.mz_dir), "exe_name": "Launcher.exe", "port": 19255, "dry_run": False},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 200, launched)
        self.assertTrue(launched["launched"])
        self.assertFalse(launched["dry_run"])
        self.assertEqual(launched["pid"], 42424)
        self.assertEqual(launched["port"], 19255)
        self.assertEqual(launched["exe_name"], "Launcher.exe")
        self.assertEqual(len(self.launched_processes), 1)
        call_args, call_cwd = self.launched_processes[0]
        self.assertEqual(call_cwd, self.mz_dir.resolve())
        self.assertEqual(
            call_args,
            [
                str((self.mz_dir / "Launcher.exe").resolve()),
                "--remote-debugging-port=19255",
                "--remote-debugging-address=127.0.0.1",
            ],
        )

        # detect 与默认 scan 自动复用该 last_port=19255
        code, det = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mz_dir)})
        self.assertEqual(code, 200)
        self.assertEqual(det["last_port"], 19255)

        code, scan = self.api("/api/rpg/mvmz/scan")
        self.assertEqual(code, 200)
        self.assertIn(19255, scan["ports_scanned"])

        # 启动器抛错 -> 503 launch_failed
        self.fail_next_launch = True
        code, fail = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": str(self.mz_dir), "port": 19256, "dry_run": False},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 503)
        self.assertEqual(fail, {"error": "launch_failed"})

        self.assertTrue(self.engine.verify_audit()["ok"])
        event_types = {ev["event_type"] for ev in self.engine.kernel.storage.list_audit_events()}
        self.assertIn("rpg_mvmz_launch", event_types)

    def test_stop_hook_closes_cdp_session_and_rejects_retained_calls(self) -> None:
        code, _ = self.api(
            "/api/rpg/mvmz/connect",
            "POST",
            {"ws_url": "ws://127.0.0.1:9222/devtools/page/stoptest"},
        )
        self.assertEqual(code, 200)
        session = self.created_sessions[-1]
        self.assertFalse(session.closed)
        retained_status = self.ui._routes[("GET", "/api/rpg/status")][1]

        self.ui.stop()
        self.assertTrue(session.closed)
        self.assertEqual(session.close_count, 1)
        # 停机后通过残留引用直接调用 handler 必须拒绝（503）
        with self.assertRaises(HttpJsonError) as ctx:
            retained_status(SimpleNamespace(token_role="admin", headers=Message(), path="/api/rpg/status"))
        self.assertEqual((ctx.exception.status, ctx.exception.error), (503, "rpg_studio_stopped"))
        # 幂等 stop 不重复触发错误
        self.ui.stop()
        self.assertEqual(session.close_count, 1)

    def test_coexists_with_external_ui_plugin_dir_and_unregisters_cleanly(self) -> None:
        ext_dir = self.root / "ext_rpg_studio"
        ext_dir.mkdir()
        (ext_dir / "jizai-ui-plugin.json").write_text(
            json.dumps(
                {
                    "id": PLUGIN_NAME,
                    "kind": "panel",
                    "title": "RPG Studio",
                    "entry": "rpg.js",
                    "order": 36,
                }
            ),
            encoding="utf-8",
        )
        (ext_dir / "rpg.js").write_text("export function activate(ctx) {}\n", encoding="utf-8")

        engine2 = JizaiEngine(home=self.root / "jizai_home_2", load_plugins=False, drivers=[])
        self.addCleanup(engine2.close)
        engine2.list_windows = Mock(return_value=[])
        attach_to_engine(engine2, cdp_eval_factory=self.cdp_factory)
        with patch("jizaihou.bridges.web_ui._BUILTIN_UI_PLUGINS", ()):
            ui2 = JizaiWebWorkbench(
                engine2,
                token="admin-2",
                plugin_dirs=[ext_dir],
            ).start()
        self.addCleanup(ui2.stop)

        with closing(http.client.HTTPConnection(ui2.host, ui2.port, timeout=3)) as conn:
            conn.request("GET", "/ext/rpg_studio/rpg.js")
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertIn(b"activate", body)

        with closing(http.client.HTTPConnection(ui2.host, ui2.port, timeout=3)) as conn:
            conn.request("GET", "/api/rpg/status", headers={"Authorization": "Bearer admin-2"})
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertEqual(data["plugin"], PLUGIN_NAME)

        # 卸载后静态根与后端路由一并移除
        ui2.unregister_plugin(PLUGIN_NAME)
        with closing(http.client.HTTPConnection(ui2.host, ui2.port, timeout=3)) as conn:
            conn.request("GET", "/ext/rpg_studio/rpg.js")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)
        with closing(http.client.HTTPConnection(ui2.host, ui2.port, timeout=3)) as conn:
            conn.request("GET", "/api/rpg/status", headers={"Authorization": "Bearer admin-2"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 404)

    # ------------------------------------------------------------------
    # 6. 禁用不导入与禁用跳过注册验证（干净子进程隔离）
    # ------------------------------------------------------------------

    def test_disabled_plugins_skip_registration_and_avoid_importing_submodules(self) -> None:
        repo_root = str(Path(__file__).resolve().parent.parent)
        script = r"""
import http.client
import json
import os
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from jizaihou import JizaiEngine
from jizaihou.bridges.web_ui import JizaiWebWorkbench
from jizai_rpg.workbench_plugin import PLUGIN_NAME, attach_to_engine, register_rpg_plugin

mode = sys.argv[1]
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    engine = JizaiEngine(home=Path(tmp), load_plugins=False, drivers=[])
    try:
        attach_to_engine(engine)
        with patch("jizaihou.bridges.web_ui._BUILTIN_UI_PLUGINS", ()):
            ui = JizaiWebWorkbench(engine, token="t-admin").start()
        try:
            direct = register_rpg_plugin(ui)
            assert direct is False, f"expected register_rpg_plugin to return False in {mode}"
            assert "jizai_rpg.mvmz" not in sys.modules, "jizai_rpg.mvmz must not be imported when disabled"
            assert "jizai_rpg.vxace_live" not in sys.modules, "jizai_rpg.vxace_live must not be imported when disabled"
            assert "jizai_rpg.vxace_map" not in sys.modules, "jizai_rpg.vxace_map must not be imported when disabled"
            assert "jizai_rpg.vxace_scout" not in sys.modules, "jizai_rpg.vxace_scout must not be imported when disabled"
            assert "jizai_rpg.vxace_doctor" not in sys.modules, "jizai_rpg.vxace_doctor must not be imported when disabled"
            assert "jizai_rpg.save_backup" not in sys.modules, "jizai_rpg.save_backup must not be imported when disabled"
            with closing(http.client.HTTPConnection(ui.host, ui.port, timeout=3)) as conn:
                conn.request("GET", "/api/rpg/status", headers={"Authorization": "Bearer t-admin"})
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                assert resp.status == 404, (resp.status, body)
        finally:
            ui.stop()
    finally:
        engine.close()
print("OK:" + mode)
"""
        for mode, env_extra in (
            ("global_disable", {"JIZAIHOU_DISABLE_PLUGINS": "1", "JIZAIHOU_DISABLED_PLUGINS": ""}),
            ("named_disable", {"JIZAIHOU_DISABLE_PLUGINS": "0", "JIZAIHOU_DISABLED_PLUGINS": "rpg_studio"}),
        ):
            env = {**os.environ, **env_extra, "PYTHONPATH": repo_root}
            proc = subprocess.run(
                [sys.executable, "-B", "-W", "error::ResourceWarning", "-c", script, mode],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Subprocess failed for {mode}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn(f"OK:{mode}", proc.stdout)

    # ------------------------------------------------------------------
    # 7. 路径去引号、普通文件回退定位与 Game.rgss3a 加密包探测
    # ------------------------------------------------------------------

    def test_path_sanitization_file_fallback_and_rgss3a_detection(self) -> None:
        (self.game_dir / "Game.exe").write_bytes(b"VX_GAME")
        expected_vx = str(self.game_dir.resolve())
        expected_mz = str(self.mz_dir.resolve())
        expected_mv = str(self.mv_dir.resolve())

        # 1. 首尾成对引号与空白清洗 + 普通文件 / Data / Save / www 子文件回退
        vx_variants = (
            f'"{self.game_dir}"',
            f"'{self.game_dir}'",
            f'  "{self.game_dir}"  ',
            f'"{self.game_dir / "Game.exe"}"',
            str(self.game_dir / "Game.exe"),
            f'"{self.game_dir / "Save" / "Save01.rvdata2"}"',
            f"'{self.game_dir / 'Data' / 'System.rvdata2'}'",
        )
        for raw_path in vx_variants:
            code, det = self.api("/api/rpg/detect", "POST", {"game_dir": raw_path})
            self.assertEqual(code, 200, (raw_path, det))
            self.assertEqual(det["engine"], "vxace", raw_path)
            self.assertEqual(det["game_dir"], expected_vx, raw_path)
            self.assertFalse(det["has_rgss3a"], raw_path)

            code, opened = self.api("/api/rpg/vxace/open", "POST", {"game_dir": raw_path})
            self.assertEqual(code, 200, (raw_path, opened))
            self.assertTrue(opened["ok"], raw_path)
            self.assertEqual(opened["game_dir"], expected_vx, raw_path)

        # MZ/MV 粘贴 Game.exe、save 与 www 子文件均正确回退至游戏根目录
        for raw_path, exp_engine, exp_dir in (
            (f'"{self.mz_dir / "Game.exe"}"', "mz", expected_mz),
            (f'"{self.mz_dir / "save" / "file1.rmmzsave"}"', "mz", expected_mz),
            (f'"{self.mz_dir / "data" / "System.json"}"', "mz", expected_mz),
            (f'"{self.mv_dir / "Game.exe"}"', "mv", expected_mv),
            (f'"{self.mv_dir / "www" / "data" / "System.json"}"', "mv", expected_mv),
            (f'"{self.mv_dir / "www" / "save" / "file1.rpgsave"}"', "mv", expected_mv),
        ):
            code, det = self.api("/api/rpg/detect", "POST", {"game_dir": raw_path})
            self.assertEqual(code, 200, (raw_path, det))
            self.assertEqual(det["engine"], exp_engine, raw_path)
            self.assertEqual(det["game_dir"], exp_dir, raw_path)
            self.assertFalse(det["has_rgss3a"], raw_path)

        # mvmz/launch 兼容带引号的 Game.exe 路径
        mvmz_headers = self.arm_headers(scope="mvmz")
        code, dry = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": f'"{self.mz_dir / "Game.exe"}"', "dry_run": True},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 200, dry)
        self.assertEqual(dry["game_dir"], expected_mz)
        self.assertEqual(dry["engine"], "mz")
        self.assertEqual(dry["exe_name"], "Game.exe")

        # 普通非游戏目录下的 data/notes.txt 不得误上溯至无游戏标志的祖父目录
        misc_data = self.root / "misc_holder" / "data"
        misc_data.mkdir(parents=True)
        misc_note = misc_data / "notes.txt"
        misc_note.write_text("plain note", encoding="utf-8")
        code, misc_det = self.api("/api/rpg/detect", "POST", {"game_dir": str(misc_note)})
        self.assertEqual(code, 200, misc_det)
        self.assertEqual(misc_det["engine"], "unknown")
        self.assertEqual(misc_det["game_dir"], str(misc_data.resolve()))
        self.assertFalse(misc_det["has_rgss3a"])

        # 2. 安全校验：空串、仅引号、控制字符、NUL 报 400；单边未成对引号不得误开；不存在报 404
        for bad_dir in ("", "   ", '""', "''", '"   "', f'"{self.game_dir}\n"', f'"{self.game_dir}\x00"'):
            for ep in ("/api/rpg/detect", "/api/rpg/vxace/open", "/api/rpg/library/remove"):
                code, err = self.api(ep, "POST", {"game_dir": bad_dir})
                self.assertEqual(code, 400, (ep, bad_dir, err))
                self.assertEqual(err, {"error": "invalid_game_dir"})

        for unmatched in (f'"{self.game_dir}', f'{self.game_dir}"', f"'{self.game_dir}"):
            code, err = self.api("/api/rpg/detect", "POST", {"game_dir": unmatched})
            self.assertIn(code, (400, 404), (unmatched, err))
            self.assertIn(err["error"], ("invalid_game_dir", "game_dir_not_found"))

        code, err = self.api("/api/rpg/detect", "POST", {"game_dir": f'"{self.root / "no_such_game"}"'})
        self.assertEqual(code, 404, err)
        self.assertEqual(err, {"error": "game_dir_not_found"})

        # 3. library/remove 支持去引号与文件回退匹配
        code, rm = self.api("/api/rpg/library/remove", "POST", {"game_dir": f'"{self.mz_dir}"'})
        self.assertEqual(code, 200, rm)
        self.assertTrue(rm["removed"])
        code, rm_exe = self.api(
            "/api/rpg/library/remove",
            "POST",
            {"game_dir": f"'{self.mv_dir / 'Game.exe'}'"},
        )
        self.assertEqual(code, 200, rm_exe)
        self.assertTrue(rm_exe["removed"])

        # 4. Game.rgss3a 加密包探测（无明文 Data/ -> unknown + has_rgss3a=True 且不入库；有明文 Data/ -> vxace + has_rgss3a=True）
        enc_dir = self.root / "encrypted_vxace"
        enc_dir.mkdir()
        (enc_dir / "Game.rgss3a").write_bytes(b"RGSSAD\x00\x03FAKE")
        (enc_dir / "Game.exe").write_bytes(b"VX_ENC")

        code, enc_det = self.api("/api/rpg/detect", "POST", {"game_dir": f'"{enc_dir / "Game.exe"}"'})
        self.assertEqual(code, 200, enc_det)
        self.assertEqual(enc_det["game_dir"], str(enc_dir.resolve()))
        self.assertEqual(enc_det["engine"], "unknown")
        self.assertTrue(enc_det["has_rgss3a"])

        code, lib_now = self.api("/api/rpg/library")
        self.assertEqual(code, 200)
        self.assertNotIn(str(enc_dir.resolve()), {it["game_dir"] for it in lib_now["items"]})

        # 同目录存在明文 Data/System.rvdata2 与 Game.rgss3a 时仍正常识别为 vxace
        (self.game_dir / "Game.rgss3a").write_bytes(b"RGSSAD\x00\x03FAKE")
        code, hybrid_det = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.game_dir)})
        self.assertEqual(code, 200, hybrid_det)
        self.assertEqual(hybrid_det["engine"], "vxace")
        self.assertTrue(hybrid_det["has_rgss3a"])

    # ------------------------------------------------------------------
    # 8. 二轮红队回归：UNC 阻断 / 只读隔离 / 目录自回退 / save_in_root / 诊断 / 并发探活 / 无泄漏启动
    # ------------------------------------------------------------------

    def test_unc_and_device_paths_blocked_before_resolve(self) -> None:
        mvmz_headers = self.arm_headers(scope="mvmz")
        unc_samples = (
            r"\\attacker.invalid\share\game",
            "//attacker.invalid/share/game",
            r"\\?\UNC\attacker.invalid\share\game",
            "//?/UNC/attacker.invalid/share/game",
            r"\\.\pipe\rpg_pipe",
            r"\/attacker.invalid/share",
            r"/\attacker.invalid\share",
            r'"\\attacker.invalid\share\game"',
        )
        with patch.object(Path, "resolve", side_effect=AssertionError("Path.resolve must not run on UNC")):
            for bad_unc in unc_samples:
                for ep, hdrs in (
                    ("/api/rpg/detect", None),
                    ("/api/rpg/vxace/open", None),
                    ("/api/rpg/library/remove", None),
                    ("/api/rpg/mvmz/launch", mvmz_headers),
                ):
                    code, err = self.api(ep, "POST", {"game_dir": bad_unc}, headers=hdrs)
                    self.assertEqual(code, 400, (ep, bad_unc, err))
                    self.assertEqual(err, {"error": "invalid_game_dir"})

    def test_readonly_token_isolated_from_library_and_active_admin_sessions(self) -> None:
        other_vxace = self.root / "other_vxace"
        _build_synthetic_database(other_vxace / "Data")
        (other_vxace / "Save").mkdir(parents=True, exist_ok=True)
        (other_vxace / "Save" / "Save01.rvdata2").write_bytes(_build_rgss3_standard_save_bytes())

        # 管理员先打开 self.game_dir 并连接 MV/MZ 会话
        self.assertEqual(self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})[0], 200)
        admin_ws = "ws://127.0.0.1:9222/devtools/page/admin1"
        self.assertEqual(self.api("/api/rpg/mvmz/connect", "POST", {"ws_url": admin_ws})[0], 200)
        admin_session = self.created_sessions[-1]

        # 只读令牌探测 mz_dir 可正常返回，但绝不写入内存或磁盘库
        code, det = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mz_dir)}, token=self.READER_TOKEN)
        self.assertEqual(code, 200, det)
        self.assertEqual(det["engine"], "mz")
        code, lib = self.api("/api/rpg/library")
        self.assertEqual(code, 200)
        self.assertEqual([it["game_dir"] for it in lib["items"]], [str(self.game_dir.resolve())])

        # 只读令牌试图打开不同 VX Ace 目录 -> 403 且不覆盖管理员会话
        code, err = self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(other_vxace)}, token=self.READER_TOKEN)
        self.assertEqual(code, 403, err)
        self.assertEqual(err, {"error": "readonly_token"})
        code, status = self.api("/api/rpg/status")
        self.assertEqual(status["vxace"]["game_dir"], str(self.game_dir.resolve()))

        # 只读令牌打开同一目录 -> 200 且不重复修改库
        code, same_open = self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)}, token=self.READER_TOKEN)
        self.assertEqual(code, 200, same_open)

        # 只读令牌试图把 MV/MZ 切到其他会话 -> 403 且管理员原会话不被关闭
        code, err = self.api(
            "/api/rpg/mvmz/connect",
            "POST",
            {"ws_url": "ws://127.0.0.1:9222/devtools/page/hijack"},
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 403, err)
        self.assertEqual(err, {"error": "readonly_token"})
        self.assertFalse(admin_session.closed)
        self.assertEqual(self.api("/api/rpg/status")[1]["mvmz"]["ws_url"], admin_ws)

        # 只读令牌连接同一 MV/MZ 地址 -> 200 且复用管理员会话不关闭重连
        code, same_conn = self.api("/api/rpg/mvmz/connect", "POST", {"ws_url": admin_ws}, token=self.READER_TOKEN)
        self.assertEqual(code, 200, same_conn)
        self.assertFalse(admin_session.closed)
        self.assertEqual(admin_session.close_count, 0)

    def test_directory_self_fallback_save_in_root_and_launch_warnings(self) -> None:
        # 完整 MV 目录同时在 www/js 下有 rpg_core.js，确保 www/ 与 www/data/ 仍正确回退至游戏根目录
        (self.mv_dir / "www" / "js").mkdir(parents=True, exist_ok=True)
        (self.mv_dir / "www" / "js" / "rpg_core.js").write_text("// mv core\n", encoding="utf-8")

        expected_vx = str(self.game_dir.resolve())
        expected_mz = str(self.mz_dir.resolve())
        expected_mv = str(self.mv_dir.resolve())

        for raw_dir, exp_engine, exp_dir in (
            (str(self.game_dir / "Data"), "vxace", expected_vx),
            (f'"{self.game_dir / "Save"}"', "vxace", expected_vx),
            (str(self.mz_dir / "data"), "mz", expected_mz),
            (str(self.mz_dir / "save"), "mz", expected_mz),
            (str(self.mv_dir / "www"), "mv", expected_mv),
            (str(self.mv_dir / "www" / "data"), "mv", expected_mv),
            (str(self.mv_dir / "www" / "save"), "mv", expected_mv),
        ):
            code, det = self.api("/api/rpg/detect", "POST", {"game_dir": raw_dir})
            self.assertEqual(code, 200, (raw_dir, det))
            self.assertEqual(det["engine"], exp_engine, raw_dir)
            self.assertEqual(det["game_dir"], exp_dir, raw_dir)

        # 普通非游戏目录 misc_holder/data 自身不得误回退至父目录
        misc_data = self.root / "plain_holder" / "data"
        misc_data.mkdir(parents=True)
        code, misc_det = self.api("/api/rpg/detect", "POST", {"game_dir": str(misc_data)})
        self.assertEqual(code, 200, misc_det)
        self.assertEqual(misc_det["engine"], "unknown")
        self.assertEqual(misc_det["game_dir"], str(misc_data.resolve()))

        # VX Ace Save/ 子目录布局 save_in_root=False，原版根目录存档布局 save_in_root=True
        code, det_sub = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.game_dir)})
        self.assertEqual(code, 200)
        self.assertFalse(det_sub["save_in_root"])
        self.assertEqual(det_sub["launch_warnings"], [])
        self.assertEqual(self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})[0], 200)
        self.assertFalse(self.api("/api/rpg/status")[1]["vxace"]["save_in_root"])

        root_vx = self.root / "vxace_root_saves"
        _build_synthetic_database(root_vx / "Data")
        (root_vx / "Save01.rvdata2").write_bytes(_build_rgss3_standard_save_bytes())
        code, det_root = self.api("/api/rpg/detect", "POST", {"game_dir": str(root_vx)})
        self.assertEqual(code, 200, det_root)
        self.assertTrue(det_root["save_in_root"])
        self.assertEqual(self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(root_vx)})[0], 200)
        self.assertTrue(self.api("/api/rpg/status")[1]["vxace"]["save_in_root"])

        # MV/MZ 启动诊断：干净目录无告警；package.json --disable-devtools 与 steam_api*.dll 均准确检出
        code, clean_mz = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mz_dir)})
        self.assertEqual(clean_mz["launch_warnings"], [])

        (self.mz_dir / "package.json").write_text(
            json.dumps({"name": "mz", "chromium-args": "--force-color-profile=srgb --disable-devtools"}),
            encoding="utf-8",
        )
        (self.mz_dir / "steam_api64.dll").write_bytes(b"STEAM")
        code, warned_mz = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mz_dir)})
        self.assertEqual(code, 200, warned_mz)
        self.assertEqual(warned_mz["launch_warnings"], ["disable_devtools_flag", "steam_drm_detected"])

        (self.mv_dir / "www" / "package.json").write_text(
            json.dumps({"name": "mv", "chromium-args": "--disable-devtools"}),
            encoding="utf-8-sig",
        )
        (self.mv_dir / "steam_api.dll").write_bytes(b"STEAM32")
        code, warned_mv = self.api("/api/rpg/detect", "POST", {"game_dir": str(self.mv_dir)})
        self.assertEqual(code, 200, warned_mv)
        self.assertEqual(warned_mv["launch_warnings"], ["disable_devtools_flag", "steam_drm_detected"])

    def test_mvmz_scan_concurrent_tcp_probe_and_connect_browser_url_filtering(self) -> None:
        # 挑选 4 个真实未监听回环端口，验证并发探活快速完成且 0 次调用 discover_cdp_targets
        closed_ports: list[int] = []
        for _ in range(4):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                closed_ports.append(s.getsockname()[1])
        closed_ports = list(dict.fromkeys(closed_ports))
        self.engine.discover_cdp_targets = Mock(side_effect=AssertionError("must not call discover when no port open"))

        t0 = time.monotonic()
        code, empty_scan = self.api(f"/api/rpg/mvmz/scan?ports={','.join(str(p) for p in closed_ports)}")
        elapsed = time.monotonic() - t0
        self.assertEqual(code, 200, empty_scan)
        self.assertEqual(empty_scan["ports_scanned"], closed_ports)
        self.assertEqual(empty_scan["targets"], [])
        self.assertLess(elapsed, 2.0)

        # 开 1 个真实回环监听端口，验证仅将该监听端口传给 discover_cdp_targets
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(2)
            open_port = listener.getsockname()[1]
            probe_ports = [closed_ports[0], open_port, closed_ports[1]]
            self.engine.discover_cdp_targets = Mock(
                return_value=[
                    {
                        "type": "page",
                        "title": "Live RPG",
                        "url": "file:///game/index.html",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{open_port}/devtools/page/live",
                    }
                ]
            )
            code, live_scan = self.api(f"/api/rpg/mvmz/scan?ports={','.join(str(p) for p in probe_ports)}")
            self.assertEqual(code, 200, live_scan)
            self.assertEqual(live_scan["ports_scanned"], probe_ports)
            self.assertEqual(len(live_scan["targets"]), 1)
            self.assertEqual(live_scan["targets"][0]["port"], open_port)
            self.engine.discover_cdp_targets.assert_called_once()
            called_ports = self.engine.discover_cdp_targets.call_args.args[0]
            self.assertEqual(called_ports, [open_port])

        # discover_loopback_ws_for_port 必须严格过滤 devtools://、chrome://、edge://，全过滤时返回 404
        self.engine.discover_cdp_targets = Mock(
            return_value=[
                {
                    "type": "page",
                    "title": "DevTools",
                    "url": "devtools://devtools/bundled/inspector.html",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/dt",
                },
                {
                    "type": "page",
                    "title": "Chrome",
                    "url": "chrome://version/",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/ch",
                },
                {
                    "type": "page",
                    "title": "Edge",
                    "url": "edge://settings/",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/ed",
                },
            ]
        )
        code, not_found = self.api("/api/rpg/mvmz/connect", "POST", {"port": 9222})
        self.assertEqual(code, 404, not_found)
        self.assertEqual(not_found, {"error": "cdp_target_not_found"})

    def test_mvmz_launch_real_detached_popen_flags_and_zero_resource_warning(self) -> None:
        # 1. 不注入 process_launcher 时验证真实 subprocess.Popen 传参（DEVNULL + 脱离标志）
        eng = JizaiEngine(home=self.root / "launch_home", load_plugins=False, drivers=[])
        self.addCleanup(eng.close)
        eng.list_windows = Mock(return_value=[])
        attach_to_engine(eng, cdp_eval_factory=self.cdp_factory)
        with patch("jizaihou.bridges.web_ui._BUILTIN_UI_PLUGINS", ()):
            wb = JizaiWebWorkbench(eng, token="launch-admin").start()
        self.addCleanup(wb.stop)

        def _req(path: str, body: dict, hdrs: dict[str, str] | None = None) -> tuple[int, dict]:
            req_h = {"Authorization": "Bearer launch-admin", "Content-Type": "application/json"}
            if hdrs:
                req_h.update(hdrs)
            with closing(http.client.HTTPConnection(wb.host, wb.port, timeout=3)) as conn:
                conn.request("POST", path, body=json.dumps(body).encode("utf-8"), headers=req_h)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode("utf-8"))

        code, arm_res = _req("/api/rpg/arm", {"scope": "mvmz", "ttl_sec": 60})
        self.assertEqual(code, 200, arm_res)
        arm_h = {"X-Jizai-Arm": arm_res["arm_token"]}

        captured_kwargs: dict[str, object] = {}

        def _fake_popen(args: list[str], **kwargs: object) -> SimpleNamespace:
            captured_kwargs.update(kwargs)
            return SimpleNamespace(pid=51515)

        with patch("jizai_rpg.workbench_plugin.subprocess.Popen", side_effect=_fake_popen):
            code, res = _req(
                "/api/rpg/mvmz/launch",
                {"game_dir": str(self.mz_dir), "port": 19260, "dry_run": False},
                arm_h,
            )
        self.assertEqual(code, 200, res)
        self.assertTrue(res["launched"])
        self.assertEqual(res["pid"], 51515)
        self.assertEqual(captured_kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(captured_kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(captured_kwargs.get("stderr"), subprocess.DEVNULL)
        self.assertIs(captured_kwargs.get("close_fds"), True)
        if os.name == "nt":
            expected_flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            self.assertEqual(captured_kwargs.get("creationflags"), expected_flags)
        else:
            self.assertIs(captured_kwargs.get("start_new_session"), True)

        # 2. 真实 subprocess.Popen 脱离启动 + 强制 GC，在 -W error::ResourceWarning 下绝对零警告
        marker = self.root / "detached_alive.txt"
        child_code = (
            "import pathlib, sys, time; "
            "time.sleep(0.15); "
            "pathlib.Path(sys.argv[1]).write_text('ok', encoding='utf-8')"
        )
        pid = _spawn_detached_process([sys.executable, "-B", "-c", child_code, str(marker)], self.root)
        self.assertIsInstance(pid, int)
        gc.collect()
        deadline = time.monotonic() + 5.0
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.is_file(), "detached child process should survive handle detach and finish")
        self.assertEqual(marker.read_text(encoding="utf-8"), "ok")
        gc.collect()

    def test_vxace_live_route_contract_errors_and_cleanup(self) -> None:
        from jizai_rpg.vxace_live import VxAceLiveError

        # 1. 未打开 VX Ace 工作区时 -> 400 vxace_not_open（不触碰进程发现器）
        code, payload = self.api("/api/rpg/vxace/live")
        self.assertEqual(code, 400, payload)
        self.assertEqual(payload, {"error": "vxace_not_open"})
        self.assertEqual(self.live_finder_calls, 0)

        # 打开工作区（只读令牌与管理员都应可调 GET /api/rpg/vxace/live）
        self.assertEqual(
            self.api("/api/rpg/vxace/open", "POST", {"game_dir": str(self.game_dir)})[0],
            200,
        )

        # 2. 省略 pid + 单个进程 -> 200 自动选中、默认 include_route=False，且 with 释放句柄
        code, live_auto = self.api("/api/rpg/vxace/live")
        self.assertEqual(code, 200, live_auto)
        self.assertEqual(live_auto["pid"], 3456)
        self.assertEqual(live_auto["map"]["map_id"], 1)
        self.assertEqual(live_auto["player"]["source"], "live_player_memory")
        self.assertIsNone(live_auto["route"])
        self.assertEqual(self.live_finder_calls, 1)
        probe0 = self.created_live_probes[-1]
        self.assertTrue(probe0.entered and probe0.closed)
        self.assertEqual(probe0.exit_count, 1)
        self.assertEqual(probe0.game_dir, self.game_dir.resolve())
        self.assertEqual(probe0.calls, [(False, None)])

        # 3. 显式 pid + include_route=true + goal=5,8（跳过 process_finder）
        finder_before = self.live_finder_calls
        code, live_route = self.api(
            "/api/rpg/vxace/live?pid=8899&include_route=true&goal=5,8",
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, live_route)
        self.assertEqual(self.live_finder_calls, finder_before)
        self.assertEqual(live_route["pid"], 8899)
        self.assertEqual(live_route["route"]["goal"], [5, 8])
        probe1 = self.created_live_probes[-1]
        self.assertEqual(probe1.pid, 8899)
        self.assertEqual(probe1.calls, [(True, (5, 8))])
        self.assertTrue(probe1.closed)

        # 4. 0 个进程 -> 404 vxace_process_not_found；多个进程 -> 409 multiple_vxace_processes
        self.live_processes = []
        code, err = self.api("/api/rpg/vxace/live")
        self.assertEqual((code, err), (404, {"error": "vxace_process_not_found"}))

        self.live_processes = [
            {"pid": 1111, "name": "Game.exe", "exe_path": ""},
            {"pid": 2222, "name": "Game.exe", "exe_path": ""},
        ]
        code, err = self.api("/api/rpg/vxace/live")
        self.assertEqual((code, err), (409, {"error": "multiple_vxace_processes"}))
        self.live_processes = [{"pid": 3456, "name": "Game.exe", "exe_path": ""}]

        # 5. 非法 pid / include_route / goal -> 400
        for bad_pid in ("0", "-1", "abc", "4294967296", "99999999999", "1.5", "%2B12", "%20"):
            code, err = self.api(f"/api/rpg/vxace/live?pid={bad_pid}")
            self.assertEqual((code, err), (400, {"error": "invalid_pid"}), bad_pid)
        code, err = self.api("/api/rpg/vxace/live?pid=1&pid=2")
        self.assertEqual((code, err), (400, {"error": "invalid_pid"}))

        for bad_route in ("maybe", "2", "truthy"):
            code, err = self.api(f"/api/rpg/vxace/live?include_route={bad_route}")
            self.assertEqual((code, err), (400, {"error": "invalid_include_route"}), bad_route)

        for bad_goal in ("-1,2", "1,-2", "abc", "1", "1,2,3", "1,%202", "1.5,2", "%20"):
            code, err = self.api(f"/api/rpg/vxace/live?goal={bad_goal}")
            self.assertEqual((code, err), (400, {"error": "invalid_goal"}), bad_goal)
        code, err = self.api("/api/rpg/vxace/live?goal=1,2&goal=3,4")
        self.assertEqual((code, err), (400, {"error": "invalid_goal"}))

        # 6. VxAceLiveError / 缺 jizaihou / 权限不足 -> 503 vxace_live_unavailable（零敏感泄漏且释放句柄）
        for exc in (
            VxAceLiveError("secret C:\\Users\\hidden\\Game.exe failed"),
            ModuleNotFoundError("No module named 'jizaihou'"),
            PermissionError("OpenProcess ACCESS_DENIED"),
        ):
            self.live_finder_error = exc
            code, err = self.api("/api/rpg/vxace/live")
            self.assertEqual((code, err), (503, {"error": "vxace_live_unavailable"}))
            self.assertNotIn("secret", json.dumps(err))
            self.assertNotIn("Game.exe", json.dumps(err))
        self.live_finder_error = None

        self.live_probe_error = VxAceLiveError("attach failed at C:\\secret\\path")
        code, err = self.api("/api/rpg/vxace/live?pid=3456")
        self.assertEqual((code, err), (503, {"error": "vxace_live_unavailable"}))
        self.live_probe_error = None

        self.live_overview_error = VxAceLiveError("scan failed at 0x12345678")
        code, err = self.api("/api/rpg/vxace/live?pid=3456")
        self.assertEqual((code, err), (503, {"error": "vxace_live_unavailable"}))
        self.assertTrue(self.created_live_probes[-1].closed)
        self.live_overview_error = None

        # 7. _redact 响应脱敏验证
        self.live_overview_override = {
            "engine": "vxace",
            "mode": "live_native",
            "pid": 3456,
            "token": "super-secret-value",
            "map": {"found": True, "map_id": 1, "map_name": "伊利亚斯维尔"},
        }
        code, redacted = self.api("/api/rpg/vxace/live?pid=3456")
        self.assertEqual(code, 200, redacted)
        self.assertNotIn("super-secret-value", json.dumps(redacted))
        self.live_overview_override = None

        # 8. 停机后通过残留引用直接调 handle_vxace_live -> 503 rpg_studio_stopped
        retained_live = self.ui._routes[("GET", "/api/rpg/vxace/live")][1]
        self.ui.stop()
        with self.assertRaises(HttpJsonError) as ctx:
            retained_live(SimpleNamespace(token_role="admin", headers=Message(), path="/api/rpg/vxace/live"))
        self.assertEqual((ctx.exception.status, ctx.exception.error), (503, "rpg_studio_stopped"))

    # ------------------------------------------------------------------
    # 9. 存档自动备份 4 条路由：状态/配置持久化/隔离/立即快照/安全恢复/停机重入
    # ------------------------------------------------------------------

    def test_auto_backup_routes_vxace_and_mvmz_lifecycle_audit_and_guards(self) -> None:
        from urllib.parse import quote

        cfg_file = self.engine.kernel.home / "rpg_auto_backup.json"
        backups_base = self.engine.kernel.home / "rpg_auto_backups"

        # 1. 默认关闭态：只读查询 0 写盘、0 线程、不生成配置文件和目录
        code, st0 = self.api("/api/rpg/backup/auto/status")
        self.assertEqual(code, 200, st0)
        self.assertFalse(st0["enabled"])
        self.assertFalse(st0["watcher_running"])
        self.assertIsNone(st0["game_dir"])
        self.assertEqual(st0["snapshots"], [])
        self.assertFalse(cfg_file.exists())
        self.assertFalse(backups_base.exists())

        # 查询 VX Ace 与 MZ 目录状态（不写盘，且不污染 rpg_library.json）
        code, st_vx = self.api(f"/api/rpg/backup/auto/status?game_dir={quote(str(self.game_dir))}")
        self.assertEqual(code, 200, st_vx)
        self.assertEqual(st_vx["engine"], "vxace")
        self.assertFalse(st_vx["enabled"])
        self.assertFalse(st_vx["configured"])
        self.assertEqual(st_vx["save_count"], 2)
        self.assertTrue(Path(st_vx["backup_root"]).resolve().is_relative_to(backups_base.resolve()))
        self.assertFalse(Path(st_vx["backup_root"]).resolve().is_relative_to(self.game_dir.resolve()))
        self.assertFalse(cfg_file.exists())
        self.assertFalse(backups_base.exists())

        # 2. 参数与安全门禁（UNC、不存在、不支持目录、越界策略、bool 冒充 int、未知字段）
        with patch.object(Path, "resolve", side_effect=AssertionError("must not resolve UNC")):
            code, err = self.api(
                "/api/rpg/backup/auto/config",
                "POST",
                {"game_dir": r"\\attacker.invalid\share\game", "enabled": True},
            )
            self.assertEqual((code, err), (400, {"error": "invalid_game_dir"}))

        code, err = self.api(
            "/api/rpg/backup/auto/config",
            "POST",
            {"game_dir": str(self.root / "missing_game"), "enabled": True},
        )
        self.assertEqual((code, err), (404, {"error": "game_dir_not_found"}))

        code, err = self.api(
            "/api/rpg/backup/auto/config",
            "POST",
            {"game_dir": str(self.unknown_dir), "enabled": True},
        )
        self.assertEqual((code, err), (400, {"error": "unsupported_game_dir"}))

        for bad_body in (
            {"game_dir": str(self.game_dir), "unknown_flag": 1},
            {"game_dir": str(self.game_dir), "interval_sec": 0.5},
            {"game_dir": str(self.game_dir), "max_snapshots": True},
            {"game_dir": str(self.game_dir), "max_total_mb": 4},
            {"game_dir": str(self.game_dir), "enabled": "yes"},
            {"game_dir": str(self.game_dir), "enabled": True, "policy": {"enabled": False}},
        ):
            code, err = self.api("/api/rpg/backup/auto/config", "POST", bad_body)
            self.assertEqual(code, 400, (bad_body, err))

        # 3. 管理员写入 VX Ace 配置（先保持 enabled=False，不启后台线程，仅写独立 rpg_auto_backup.json）
        self.assertEqual(self.api("/api/rpg/detect", "POST", {"game_dir": str(self.game_dir)})[0], 200)
        code, cfg_vx = self.api(
            "/api/rpg/backup/auto/config",
            "POST",
            {
                "game_dir": str(self.game_dir),
                "enabled": False,
                "interval_sec": 2.0,
                "max_snapshots": 10,
                "max_total_mb": 64,
                "include_autosave": True,
                "include_system_save": False,
            },
        )
        self.assertEqual(code, 200, cfg_vx)
        self.assertTrue(cfg_vx["ok"])
        self.assertTrue(cfg_vx["persisted"])
        self.assertFalse(cfg_vx["enabled"])
        self.assertFalse(cfg_vx["watcher_running"])
        self.assertTrue(cfg_file.is_file())

        # 严守 rpg_library.json 6 字段白名单零污染
        lib_data = json.loads((self.engine.kernel.home / "rpg_library.json").read_text(encoding="utf-8"))
        for rec in lib_data["items"]:
            self.assertEqual(
                set(rec.keys()),
                {"game_dir", "engine", "title", "exe_name", "last_port", "last_opened"},
            )

        # 4. 立即快照（VX Ace + 去重 + 外部隔离目录，绝不触碰 Save/_versions/）
        code, run1 = self.api("/api/rpg/backup/auto/run", "POST", {"game_dir": str(self.game_dir)})
        self.assertEqual(code, 200, run1)
        self.assertEqual(run1["created_count"], 2)
        self.assertEqual(run1["skipped_unchanged"], 0)
        self.assertFalse((self.game_dir / "_versions").exists())
        self.assertFalse((self.game_dir / "Save" / "_versions").exists())

        save01_snap = next(s for s in run1["created"] if s["save_name"] == "Save01.rvdata2")
        code, run2 = self.api("/api/rpg/backup/auto/run", "POST", {"game_dir": str(self.game_dir)})
        self.assertEqual(code, 200, run2)
        self.assertEqual(run2["created_count"], 0)
        self.assertEqual(run2["skipped_unchanged"], 2)

        # 5. 开启后台守护（enabled=True）自动捕获存档变动，随后关闭回收线程
        code, en_res = self.api(
            "/api/rpg/backup/auto/config",
            "POST",
            {"game_dir": str(self.game_dir), "enabled": True, "interval_sec": 1.0},
        )
        self.assertEqual(code, 200, en_res)
        self.assertTrue(en_res["enabled"])
        self.assertTrue(en_res["watcher_running"])

        # 修改 Save01.rvdata2 内容（合法 Marshal 4.8），等待守护线程自动捕获第 3 份快照
        save01_path = self.game_dir / "Save" / "Save01.rvdata2"
        save01_orig = save01_path.read_bytes()
        save01_modified = _build_rgss3_standard_save_bytes(gold=88888, map_id=1, x=10, y=15)
        save01_path.write_bytes(save01_modified)

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            _, st_poll = self.api(f"/api/rpg/backup/auto/status?game_dir={quote(str(self.game_dir))}")
            if st_poll["snapshot_count"] >= 3:
                break
            time.sleep(0.1)
        self.assertGreaterEqual(st_poll["snapshot_count"], 3, st_poll)

        # 关闭自动备份 -> 守护线程立即停止回收
        code, dis_res = self.api(
            "/api/rpg/backup/auto/config",
            "POST",
            {"game_dir": str(self.game_dir), "enabled": False},
        )
        self.assertEqual(code, 200, dis_res)
        self.assertFalse(dis_res["enabled"])
        self.assertFalse(dis_res["watcher_running"])

        # 6. 安全恢复 VX Ace（409 防串仓 + dry_run 预检 + 实写留 pre_restore + 损坏/缺失拦截）
        vx_arm = self.arm_headers(scope="vxace")
        code, err409 = self.api(
            "/api/rpg/backup/auto/restore",
            "POST",
            {
                "game_dir": str(self.game_dir),
                "expected_game_dir": str(self.mz_dir),
                "snapshot_id": save01_snap["snapshot_id"],
                "dry_run": True,
            },
            headers=vx_arm,
        )
        self.assertEqual((code, err409), (409, {"error": "workspace_mismatch"}))

        code, err404 = self.api(
            "/api/rpg/backup/auto/restore",
            "POST",
            {
                "game_dir": str(self.game_dir),
                "expected_game_dir": str(self.game_dir),
                "snapshot_id": "20990101_000000_missing",
                "dry_run": True,
            },
            headers=vx_arm,
        )
        self.assertEqual((code, err404), (404, {"error": "snapshot_not_found"}))

        code, dry_rst = self.api(
            "/api/rpg/backup/auto/restore",
            "POST",
            {
                "game_dir": str(self.game_dir),
                "expected_game_dir": str(self.game_dir),
                "snapshot_id": save01_snap["snapshot_id"],
                "dry_run": True,
            },
            headers=vx_arm,
        )
        self.assertEqual(code, 200, dry_rst)
        self.assertTrue(dry_rst["dry_run"])
        self.assertFalse(dry_rst["restored"])
        self.assertEqual(save01_path.read_bytes(), save01_modified)

        code, real_rst = self.api(
            "/api/rpg/backup/auto/restore",
            "POST",
            {
                "game_dir": str(self.game_dir),
                "expected_game_dir": str(self.game_dir),
                "snapshot_id": save01_snap["snapshot_id"],
                "dry_run": False,
            },
            headers=vx_arm,
        )
        self.assertEqual(code, 200, real_rst)
        self.assertTrue(real_rst["restored"])
        self.assertIsNotNone(real_rst["pre_restore_snapshot_id"])
        self.assertEqual(save01_path.read_bytes(), save01_orig)

        # 7. MZ 立即快照 + 篡改检测 400 sha256_mismatch + 正常恢复
        mz_save = self.mz_dir / "save" / "file1.rmmzsave"
        mz_orig = mz_save.read_bytes()
        code, mz_run = self.api("/api/rpg/backup/auto/run", "POST", {"game_dir": str(self.mz_dir)})
        self.assertEqual(code, 200, mz_run)
        mz_snap = next(s for s in mz_run["created"] if s["save_name"] == "file1.rmmzsave")
        mz_save.write_bytes(b"MUTATED_MZ_SAVE")

        mz_arm = self.arm_headers(scope="mvmz")
        code, mz_rst = self.api(
            "/api/rpg/backup/auto/restore",
            "POST",
            {
                "game_dir": str(self.mz_dir),
                "expected_game_dir": str(self.mz_dir),
                "snapshot_id": mz_snap["snapshot_id"],
                "dry_run": False,
            },
            headers=mz_arm,
        )
        self.assertEqual(code, 200, mz_rst)
        self.assertTrue(mz_rst["restored"])
        self.assertEqual(mz_save.read_bytes(), mz_orig)

        # 篡改快照载荷触发 sha256_mismatch
        mz_payload = (
            Path(mz_run["backup_root"]) / "snapshots" / mz_snap["snapshot_id"] / "file1.rmmzsave"
        )
        mz_payload.write_bytes(b"CORRUPTED_BYTES")
        code, corrupt_err = self.api(
            "/api/rpg/backup/auto/restore",
            "POST",
            {
                "game_dir": str(self.mz_dir),
                "expected_game_dir": str(self.mz_dir),
                "snapshot_id": mz_snap["snapshot_id"],
                "dry_run": True,
            },
            headers=mz_arm,
        )
        self.assertEqual((code, corrupt_err), (400, {"error": "sha256_mismatch"}))

        # 8. 审计链完整性核验
        self.assertTrue(self.engine.verify_audit()["ok"])
        ev_types = {ev["event_type"] for ev in self.engine.kernel.storage.list_audit_events()}
        self.assertTrue(
            {"rpg_backup_auto_config", "rpg_backup_auto_run", "rpg_backup_auto_restore"}.issubset(
                ev_types
            )
        )

        # 9. 损坏 rpg_auto_backup.json 保护：禁止覆盖原文件，返回 503 auto_backup_config_load_failed
        self.ui.unregister_plugin(PLUGIN_NAME)
        cfg_file.write_bytes(b"{corrupt-auto-backup-json")
        register_rpg_plugin(
            self.ui,
            cdp_eval_factory=self.cdp_factory,
            process_launcher=self.process_launcher,
            vxace_live_probe_factory=self.live_probe_factory,
            vxace_process_finder=self.live_process_finder,
        )
        code, st_bad = self.api("/api/rpg/backup/auto/status")
        self.assertEqual(code, 200, st_bad)
        self.assertTrue(st_bad["config_load_failed"])
        code, err_503 = self.api(
            "/api/rpg/backup/auto/config",
            "POST",
            {"game_dir": str(self.game_dir), "enabled": False},
        )
        self.assertEqual((code, err_503), (503, {"error": "auto_backup_config_load_failed"}))
        self.assertEqual(cfg_file.read_bytes(), b"{corrupt-auto-backup-json")

    def test_auto_backup_stop_hook_retries_failed_watcher_stop_and_rejects_retained(self) -> None:
        from jizai_rpg.save_backup import SaveBackupWatcher

        self.ui.unregister_plugin(PLUGIN_NAME)
        with patch.object(self.ui, "register_stop_hook", wraps=self.ui.register_stop_hook) as reg:
            register_rpg_plugin(
                self.ui,
                cdp_eval_factory=self.cdp_factory,
                process_launcher=self.process_launcher,
                vxace_live_probe_factory=self.live_probe_factory,
                vxace_process_finder=self.live_process_finder,
            )
            stop_cb = reg.call_args.args[0]

        code, en = self.api(
            "/api/rpg/backup/auto/config",
            "POST",
            {"game_dir": str(self.game_dir), "enabled": True, "interval_sec": 2.0},
        )
        self.assertEqual(code, 200, en)
        self.assertTrue(en["watcher_running"])

        retained = {
            path: self.ui._routes[(method, path)][1]
            for method, path in (
                ("GET", "/api/rpg/backup/auto/status"),
                ("POST", "/api/rpg/backup/auto/config"),
                ("POST", "/api/rpg/backup/auto/run"),
                ("POST", "/api/rpg/backup/auto/restore"),
            )
        }

        orig_stop = SaveBackupWatcher.stop
        call_count = 0

        def _flaky_stop(watcher_self: SaveBackupWatcher, *, timeout: float = 5.0) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("transient watcher stop failure")
            orig_stop(watcher_self, timeout=timeout)

        with patch.object(SaveBackupWatcher, "stop", autospec=True, side_effect=_flaky_stop):
            with self.assertLogs("jizai_rpg.workbench_plugin", level="ERROR"):
                stop_cb()
            self.assertEqual(call_count, 1)
            # 第二次重试成功真正停止线程，第三次幂等不再调用
            stop_cb()
            self.assertEqual(call_count, 2)
            stop_cb()
            self.assertEqual(call_count, 2)

        # 停机后通过残留引用调用 4 条新路由均返 503 rpg_studio_stopped
        for path, handler in retained.items():
            raw = b"{}"
            hdrs = Message()
            hdrs["Content-Length"] = str(len(raw))
            req = SimpleNamespace(
                token_role="admin",
                headers=hdrs,
                rfile=io.BytesIO(raw),
                path=path,
            )
            with self.assertRaises(HttpJsonError) as ctx:
                handler(req)
            self.assertEqual((ctx.exception.status, ctx.exception.error), (503, "rpg_studio_stopped"), path)

    # ------------------------------------------------------------------
    # 10. 第二波新增 4 条只读路由（map/routes, scout, doctor, backup/auto/diff）与启动联动守护
    # ------------------------------------------------------------------

    def test_vxace_map_routes_scout_doctor_and_auto_diff_routes(self) -> None:
        from urllib.parse import quote

        try:
            from test_cli_e2e import _build_synthetic_map_files
        except ImportError:
            from tests.test_cli_e2e import _build_synthetic_map_files
        from jizai_rpg.vxace_doctor import VxAceDoctorError

        _build_synthetic_map_files(self.game_dir / "Data")
        # 故意写入损坏的 CommonEvents.rvdata2，验证 GET /api/rpg/vxace/scout 默认绝不读取它
        (self.game_dir / "Data" / "CommonEvents.rvdata2").write_bytes(b"NOT_MARSHAL_SHOULD_NOT_BE_READ")

        q_game = quote(str(self.game_dir))

        # 1. GET /api/rpg/vxace/map/routes：只读可调、传送与目标路线、异常码与 UNC 拦截
        code, routes_all = self.api(
            f"/api/rpg/vxace/map/routes?game_dir={q_game}&map_id=1&x=1&y=1&max_routes=8",
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, routes_all)
        self.assertTrue(routes_all["ok"])
        self.assertEqual(routes_all["map_id"], 1)
        self.assertEqual(routes_all["transfers_total"], 1)
        self.assertTrue(routes_all["transfers"][0]["reachable"])
        self.assertEqual(routes_all["transfers"][0]["steps"], 5)

        code, route_xy = self.api(
            f"/api/rpg/vxace/map/routes?game_dir={q_game}&map_id=1&x=1&y=1&to_x=4&to_y=1",
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, route_xy)
        self.assertTrue(route_xy["reachable"])
        self.assertEqual(route_xy["steps"], 5)

        code, route_ev = self.api(
            f"/api/rpg/vxace/map/routes?game_dir={q_game}&map_id=1&x=1&y=1&to_event_id=2",
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, route_ev)
        self.assertTrue(route_ev["reachable"])
        self.assertEqual(route_ev["target_event"]["event_id"], 2)
        self.assertEqual(route_ev["target_event"]["name"], "补给宝箱")

        code, err_ev = self.api(
            f"/api/rpg/vxace/map/routes?game_dir={q_game}&map_id=1&x=1&y=1&to_event_id=999",
        )
        self.assertEqual((code, err_ev), (404, {"error": "event_not_found"}))

        for bad_q, expected_err in (
            (f"game_dir={q_game}&x=1&y=1", "invalid_map_id"),
            (f"game_dir={q_game}&map_id=0&x=1&y=1", "invalid_map_id"),
            (f"game_dir={q_game}&map_id=1&x=1", "invalid_coord"),
            (f"game_dir={q_game}&map_id=1&x=1&y=1&to_x=4", "invalid_goal"),
            (f"game_dir={q_game}&map_id=1&x=1&y=1&to_x=4&to_y=1&to_event_id=1", "invalid_goal"),
            (f"game_dir={q_game}&map_id=1&x=1&y=1&max_routes=65", "invalid_max_routes"),
        ):
            code, err = self.api(f"/api/rpg/vxace/map/routes?{bad_q}")
            self.assertEqual((code, err), (400, {"error": expected_err}), bad_q)

        # 2. GET /api/rpg/vxace/scout：只读可调、不读 CommonEvents、范围拦截
        code, scout_res = self.api(
            f"/api/rpg/vxace/scout?game_dir={q_game}&map_id=1&depth=1&max_maps=10&query={quote('宝箱')}&save_name=auto&x=1&y=1",
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, scout_res)
        self.assertTrue(scout_res["ok"])
        self.assertEqual(scout_res["matched_events_count"], 1)
        self.assertEqual(scout_res["common_events"], [])
        self.assertTrue(scout_res["maps"][0]["events"][0]["route"]["reachable"])

        for bad_q, expected_err in (
            (f"game_dir={q_game}&map_id=1&depth=4", "invalid_depth"),
            (f"game_dir={q_game}&map_id=1&max_maps=25", "invalid_max_maps"),
            (f"game_dir={q_game}&map_id=1&max_maps=0", "invalid_max_maps"),
            (f"game_dir={q_game}&map_id=1&x=1", "invalid_coord"),
        ):
            code, err = self.api(f"/api/rpg/vxace/scout?{bad_q}")
            self.assertEqual((code, err), (400, {"error": expected_err}), bad_q)

        # 3. GET /api/rpg/vxace/doctor：真实离线调用 + 可注入探针 + _redact 脱敏 + 错误码映射
        code, doc_real = self.api(
            f"/api/rpg/vxace/doctor?game_dir={q_game}&save_name=Save01.rvdata2&include_live=0",
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, doc_real)
        self.assertTrue(doc_real["ok"])
        self.assertIn(doc_real["summary_level"], ("ok", "warn", "critical"))
        self.assertTrue(doc_real["live"]["skipped"])
        self.assertEqual(self.doctor_calls[-1][1:], ("Save01.rvdata2", False))

        self.doctor_override = {
            "ok": True,
            "summary_level": "warn",
            "token": "should-be-redacted-secret",
            "findings_count": {"critical": 0, "warn": 1, "info": 0},
            "findings": [],
        }
        code, doc_redacted = self.api(f"/api/rpg/vxace/doctor?game_dir={q_game}&include_live=1")
        self.assertEqual(code, 200, doc_redacted)
        self.assertNotIn("should-be-redacted-secret", json.dumps(doc_redacted))
        self.doctor_override = None

        self.doctor_error = VxAceDoctorError("probe failed", code="process_probe_error")
        self.assertEqual(
            self.api(f"/api/rpg/vxace/doctor?game_dir={q_game}"),
            (503, {"error": "process_probe_error"}),
        )
        self.doctor_error = VxAceDoctorError("missing save", code="file_not_found")
        self.assertEqual(
            self.api(f"/api/rpg/vxace/doctor?game_dir={q_game}"),
            (404, {"error": "file_not_found"}),
        )
        self.doctor_error = VxAceDoctorError("bad pe", code="invalid_pe")
        self.assertEqual(
            self.api(f"/api/rpg/vxace/doctor?game_dir={q_game}"),
            (400, {"error": "invalid_pe"}),
        )
        self.doctor_error = None

        # 4. GET /api/rpg/backup/auto/diff：VX Ace 语义差（对比当前 + 对比快照）+ MZ 元信息差 + 异常码
        code, run_a = self.api("/api/rpg/backup/auto/run", "POST", {"game_dir": str(self.game_dir)})
        self.assertEqual(code, 200, run_a)
        snap_a = next(s["snapshot_id"] for s in run_a["created"] if s["save_name"] == "Save01.rvdata2")

        save01_path = self.game_dir / "Save" / "Save01.rvdata2"
        save01_path.write_bytes(_build_rgss3_standard_save_bytes(gold=9999, map_id=12, x=3, y=4))

        # 只读令牌对比快照 A vs 当前存档
        code, diff_cur = self.api(
            f"/api/rpg/backup/auto/diff?game_dir={q_game}&snapshot_id_a={snap_a}",
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, diff_cur)
        self.assertEqual(diff_cur["mode"], "snapshot_vs_current")
        self.assertTrue(diff_cur["semantic_available"])
        self.assertEqual(diff_cur["gold_delta"], 8799)
        self.assertTrue(diff_cur["location"]["changed"])

        # 再拍一份快照 B，对比 A vs B
        code, run_b = self.api("/api/rpg/backup/auto/run", "POST", {"game_dir": str(self.game_dir)})
        self.assertEqual(code, 200, run_b)
        snap_b = next(s["snapshot_id"] for s in run_b["created"] if s["save_name"] == "Save01.rvdata2")
        code, diff_ab = self.api(
            f"/api/rpg/backup/auto/diff?game_dir={q_game}&snapshot_id_a={snap_a}&snapshot_id_b={snap_b}&max_changes=50",
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, diff_ab)
        self.assertEqual(diff_ab["mode"], "snapshot_vs_snapshot")
        self.assertEqual(diff_ab["gold_delta"], 8799)

        # MZ 快照元信息差
        code, mz_run = self.api("/api/rpg/backup/auto/run", "POST", {"game_dir": str(self.mz_dir)})
        self.assertEqual(code, 200, mz_run)
        mz_snap = next(s["snapshot_id"] for s in mz_run["created"] if s["save_name"] == "file1.rmmzsave")
        (self.mz_dir / "save" / "file1.rmmzsave").write_text("save1_changed_longer", encoding="utf-8")
        code, mz_diff = self.api(
            f"/api/rpg/backup/auto/diff?game_dir={quote(str(self.mz_dir))}&snapshot_id_a={mz_snap}",
            token=self.READER_TOKEN,
        )
        self.assertEqual(code, 200, mz_diff)
        self.assertFalse(mz_diff["semantic_available"])
        self.assertFalse(mz_diff["same_bytes"])
        self.assertGreater(mz_diff["size_delta"], 0)

        # 异常参数与不存在快照
        self.assertEqual(
            self.api(f"/api/rpg/backup/auto/diff?game_dir={q_game}"),
            (400, {"error": "invalid_snapshot_id"}),
        )
        self.assertEqual(
            self.api(f"/api/rpg/backup/auto/diff?game_dir={q_game}&snapshot_id_a=20990101_missing"),
            (404, {"error": "snapshot_not_found"}),
        )
        self.assertEqual(
            self.api(f"/api/rpg/backup/auto/diff?game_dir={q_game}&snapshot_id_a={snap_a}&max_changes=0"),
            (400, {"error": "invalid_max_changes"}),
        )

        # 5. UNC 路径必须在调用 Path.resolve() 前拦截
        unc_q = quote(r"\\attacker.invalid\share\game")
        with patch.object(Path, "resolve", side_effect=AssertionError("Path.resolve must not run on UNC")):
            for path in (
                f"/api/rpg/vxace/map/routes?game_dir={unc_q}&map_id=1&x=1&y=1",
                f"/api/rpg/vxace/scout?game_dir={unc_q}&map_id=1",
                f"/api/rpg/vxace/doctor?game_dir={unc_q}&include_live=0",
                f"/api/rpg/backup/auto/diff?game_dir={unc_q}&snapshot_id_a={snap_a}",
            ):
                code, err = self.api(path)
                self.assertEqual((code, err), (400, {"error": "invalid_game_dir"}), path)

        # 6. 停机后通过残留引用调用 4 条新路由全部返回 503 rpg_studio_stopped
        retained = {
            path: self.ui._routes[("GET", path)][1]
            for path in (
                "/api/rpg/vxace/map/routes",
                "/api/rpg/vxace/scout",
                "/api/rpg/vxace/doctor",
                "/api/rpg/backup/auto/diff",
            )
        }
        self.ui.stop()
        for path, handler in retained.items():
            req = SimpleNamespace(token_role="admin", headers=Message(), path=path)
            with self.assertRaises(HttpJsonError) as ctx:
                handler(req)
            self.assertEqual((ctx.exception.status, ctx.exception.error), (503, "rpg_studio_stopped"), path)

    def test_mvmz_launch_activates_auto_backup_watcher_only_when_enabled(self) -> None:
        from urllib.parse import quote

        cfg_file = self.engine.kernel.home / "rpg_auto_backup.json"
        backups_base = self.engine.kernel.home / "rpg_auto_backups"
        mvmz_headers = self.arm_headers(scope="mvmz")

        # 1. 未启用自动备份时启动：auto_backup_watching=False、0 写盘、0 线程
        code, res0 = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": str(self.mz_dir), "port": 19270, "dry_run": False},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 200, res0)
        self.assertTrue(res0["launched"])
        self.assertIs(res0["auto_backup_watching"], False)
        self.assertFalse(cfg_file.exists())
        self.assertFalse(backups_base.exists())

        # 2. 在 <home>/rpg_auto_backup.json 中将 MZ 游戏配置为 enabled=False -> 依然不启动守护
        code, cfg_off = self.api(
            "/api/rpg/backup/auto/config",
            "POST",
            {"game_dir": str(self.mz_dir), "enabled": False, "interval_sec": 2.0},
        )
        self.assertEqual(code, 200, cfg_off)
        code, res_off = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": str(self.mz_dir), "port": 19271, "dry_run": False},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 200, res_off)
        self.assertIs(res_off["auto_backup_watching"], False)
        _, st_off = self.api(f"/api/rpg/backup/auto/status?game_dir={quote(str(self.mz_dir))}")
        self.assertFalse(st_off["watcher_running"])

        # 3. 模拟外部写入 <home>/rpg_auto_backup.json 开启 enabled=True（当前 watcher 未运行）
        resolved_mz = str(self.mz_dir.resolve())
        cfg_file.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "games": {
                        resolved_mz: {
                            "game_dir": resolved_mz,
                            "policy": {
                                "enabled": True,
                                "interval_sec": 2.0,
                                "max_snapshots": 10,
                                "max_total_mb": 64,
                                "include_autosave": True,
                                "include_system_save": False,
                            },
                            "updated_at": "2026-12-25T00:00:00Z",
                        }
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # dry_run=True 不触发启动守护
        code, res_dry = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": str(self.mz_dir), "port": 19272, "dry_run": True},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 200, res_dry)
        self.assertIs(res_dry["auto_backup_watching"], False)

        # dry_run=False 成功拉起游戏后自动激活 SaveBackupWatcher 并返回 auto_backup_watching=True
        code, res_on = self.api(
            "/api/rpg/mvmz/launch",
            "POST",
            {"game_dir": str(self.mz_dir), "port": 19273, "dry_run": False},
            headers=mvmz_headers,
        )
        self.assertEqual(code, 200, res_on)
        self.assertTrue(res_on["launched"])
        self.assertIs(res_on["auto_backup_watching"], True)

        code, st_on = self.api(f"/api/rpg/backup/auto/status?game_dir={quote(str(self.mz_dir))}")
        self.assertEqual(code, 200, st_on)
        self.assertTrue(st_on["watcher_running"])
        self.assertTrue(st_on["enabled"])


if __name__ == "__main__":
    unittest.main()
