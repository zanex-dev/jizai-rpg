"""`jizai_rpg.save_backup` 零注入存档自动守护备份核心与安全边界单测。

覆盖：
- 顶层 PEP 562 延迟导出与 Clean-Room（零 `jizaihou` / 零 `ctypes`）；
- `SaveBackupPolicy` 严格类型（`bool` 禁混 `int`/`float`）与范围校验；
- `detect_save_targets` 对 VX Ace（`Save/`、根布局、`*.rgss3a`、AutoSave/SystemSave）、
  MV（`www/save/` 与 `save/`）与 MZ（`save/`）布局识别；
- UNC/设备路径、Windows Junction/symlink、`backup_root` 落入 `game_dir`/`_versions/` 拦截；
- 默认 `enabled=False` 零线程、零写盘，纯 `os.stat` 跳过、SHA-256 去重零写盘；
- 滚动配额裁剪（`max_snapshots` + `max_total_mb`）；
- 安全恢复（`dry_run`、`manifest.json` + SHA-256 + VX Ace Marshal 4.8 校验 +
  `pre_restore` 快照 + `is_relative_to(game_dir)` + 原子 `os.replace`）；
- `SaveBackupWatcher` 多游戏独立策略、懒启/自收后台线程、上下文退出与幂等 `stop()` 零 `ResourceWarning`。
"""

from __future__ import annotations

import hashlib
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

import jizai_rpg
from jizai_rpg.marshal48 import RubyObject, RubySymbol, dump_marshal, dump_marshal_chunks
from jizai_rpg.save_backup import (
    SaveAutoBackupStore,
    SaveBackupError,
    SaveBackupPolicy,
    SaveBackupWatcher,
    detect_save_targets,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_vxace_save_bytes(gold: int = 100, tag: str = "v1") -> bytes:
    """构造可通过 `parse_all_chunks` 严格校验的最小合成 VX Ace `.rvdata2` 存档字节。"""
    header = {
        RubySymbol("playtime_s"): f"00:01:{gold % 60:02d}",
        RubySymbol("frame_count"): gold * 10,
    }
    contents = {
        RubySymbol("party"): RubyObject("Game_Party", {"@gold": gold}),
        RubySymbol("system"): RubyObject("Game_System", {"@version_id": 1, "@tag": tag}),
    }
    return dump_marshal_chunks([header, contents])


def _make_vxace_system_bytes(title: str = "Test VX Ace") -> bytes:
    return dump_marshal(RubyObject("RPG::System", {"@game_title": title}))


def _create_vxace_game(root: Path, *, save_in_root: bool = False, encrypted_only: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if encrypted_only:
        (root / "Game.rgss3a").write_bytes(b"RGSSAD\x00\x03mock")
    else:
        data_dir = root / "Data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "System.rvdata2").write_bytes(_make_vxace_system_bytes())
    if save_in_root:
        return root
    save_dir = root / "Save"
    save_dir.mkdir(parents=True, exist_ok=True)
    return save_dir


def _create_mv_game(root: Path, *, use_www: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if use_www:
        data_dir = root / "www" / "data"
        save_dir = root / "www" / "save"
        data_dir.mkdir(parents=True, exist_ok=True)
        save_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "System.json").write_text(json.dumps({"gameTitle": "MV Game"}), encoding="utf-8")
        return save_dir
    data_dir = root / "data"
    js_dir = root / "js"
    save_dir = root / "save"
    data_dir.mkdir(parents=True, exist_ok=True)
    js_dir.mkdir(parents=True, exist_ok=True)
    save_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "System.json").write_text(json.dumps({"gameTitle": "MV Flat"}), encoding="utf-8")
    (js_dir / "rpg_core.js").write_text("// mv core\n", encoding="utf-8")
    return save_dir


def _create_mz_game(root: Path) -> Path:
    data_dir = root / "data"
    js_dir = root / "js"
    save_dir = root / "save"
    data_dir.mkdir(parents=True, exist_ok=True)
    js_dir.mkdir(parents=True, exist_ok=True)
    save_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "System.json").write_text(json.dumps({"gameTitle": "MZ Game"}), encoding="utf-8")
    (js_dir / "rmmz_core.js").write_text("// mz core\n", encoding="utf-8")
    return save_dir


def _create_dir_link_or_junction(target: Path, link_path: Path) -> bool:
    """优先使用无特权 Windows NTFS Junction，非 Windows 使用 `os.symlink`。"""
    if os.name == "nt":
        try:
            import _winapi  # type: ignore[import-not-found]

            _winapi.CreateJunction(str(target), str(link_path))
            return True
        except (ImportError, OSError):
            pass
    try:
        os.symlink(str(target), str(link_path), target_is_directory=True)
        return True
    except OSError:
        return False


def _watcher_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "jizai-rpg-save-watcher" and t.is_alive()]


class TestLazyExportsAndCleanRoom(unittest.TestCase):
    def test_top_level_exports_and_deferred_import_without_jizaihou(self) -> None:
        expected = {
            "SaveBackupError",
            "SaveBackupPolicy",
            "SaveAutoBackupStore",
            "SaveBackupWatcher",
            "detect_save_targets",
        }
        self.assertTrue(expected.issubset(set(jizai_rpg.__all__)))

        script = r"""
import sys
sys.modules["jizaihou"] = None

import jizai_rpg
assert "jizai_rpg.save_backup" not in sys.modules, "save_backup eagerly imported"

for sym in (
    "SaveBackupError",
    "SaveBackupPolicy",
    "SaveAutoBackupStore",
    "SaveBackupWatcher",
    "detect_save_targets",
):
    assert getattr(jizai_rpg, sym) is not None, sym

assert "jizai_rpg.save_backup" in sys.modules
assert "jizai_rpg.workbench_plugin" not in sys.modules
print("OK_SAVE_BACKUP_LAZY")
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
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertIn("OK_SAVE_BACKUP_LAZY", proc.stdout)
        self.assertNotIn("ResourceWarning", proc.stderr)

    def test_clean_room_source_imports(self) -> None:
        src = (REPO_ROOT / "jizai_rpg" / "save_backup.py").read_text(encoding="utf-8")
        self.assertNotIn("import jizaihou", src)
        self.assertNotIn("from jizaihou", src)
        self.assertNotIn("import ctypes", src)
        self.assertNotIn("from ctypes", src)
        self.assertNotIn("C:\\Users\\", src)


class TestSaveBackupPolicy(unittest.TestCase):
    def test_defaults_and_roundtrip(self) -> None:
        p = SaveBackupPolicy()
        self.assertFalse(p.enabled)
        self.assertEqual(p.interval_sec, 5.0)
        self.assertIs(type(p.interval_sec), float)
        self.assertEqual(p.max_snapshots, 20)
        self.assertEqual(p.max_total_mb, 128)
        self.assertTrue(p.include_autosave)
        self.assertFalse(p.include_system_save)

        p2 = SaveBackupPolicy.from_dict(p.to_dict())
        self.assertEqual(p, p2)

        # 边界合法值与 int 自动归一为 float
        edge = SaveBackupPolicy(
            enabled=True,
            interval_sec=1,
            max_snapshots=1,
            max_total_mb=8,
            include_autosave=False,
            include_system_save=True,
        )
        self.assertEqual(edge.interval_sec, 1.0)
        self.assertIs(type(edge.interval_sec), float)

        edge_hi = SaveBackupPolicy(
            enabled=True,
            interval_sec=300.0,
            max_snapshots=200,
            max_total_mb=2048,
        )
        self.assertEqual(edge_hi.max_snapshots, 200)
        self.assertEqual(edge_hi.max_total_mb, 2048)

        # 基于 base 局部更新
        merged = SaveBackupPolicy.from_dict({"interval_sec": 12}, base=edge)
        self.assertTrue(merged.enabled)
        self.assertEqual(merged.interval_sec, 12.0)
        self.assertTrue(merged.include_system_save)

    def test_rejects_bool_as_int_and_out_of_range_and_unknown_fields(self) -> None:
        bad_kwargs_list: list[dict[str, object]] = [
            {"enabled": 1},
            {"enabled": "true"},
            {"include_autosave": 0},
            {"include_system_save": "false"},
            {"interval_sec": True},
            {"interval_sec": False},
            {"interval_sec": 0.99},
            {"interval_sec": 300.01},
            {"interval_sec": float("nan")},
            {"interval_sec": float("inf")},
            {"max_snapshots": True},
            {"max_snapshots": False},
            {"max_snapshots": 0},
            {"max_snapshots": 201},
            {"max_snapshots": 10.0},
            {"max_total_mb": True},
            {"max_total_mb": False},
            {"max_total_mb": 7},
            {"max_total_mb": 2049},
            {"max_total_mb": 64.5},
        ]
        for kwargs in bad_kwargs_list:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(SaveBackupError) as ctx:
                    SaveBackupPolicy(**kwargs)  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.code, "invalid_policy")

        with self.assertRaises(SaveBackupError) as ctx_unknown:
            SaveBackupPolicy.from_dict({"unknown_flag": 1})
        self.assertEqual(ctx_unknown.exception.code, "invalid_policy")

        with self.assertRaises(SaveBackupError):
            SaveBackupPolicy.from_dict("not_a_mapping")  # type: ignore[arg-type]


class TestDetectSaveTargetsAndSecurity(unittest.TestCase):
    def test_detect_vxace_subdir_root_and_encrypted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 1. VX Ace Save/ 子目录布局
            g1 = base / "vxace_sub"
            s1 = _create_vxace_game(g1, save_in_root=False)
            (s1 / "Save01.rvdata2").write_bytes(_make_vxace_save_bytes(10))
            (s1 / "AutoSave01.rvdata2").write_bytes(_make_vxace_save_bytes(20))
            (s1 / "SystemSave.rvdata2").write_bytes(_make_vxace_save_bytes(30))

            res1 = detect_save_targets(g1)
            self.assertEqual(res1["engine"], "vxace")
            self.assertTrue(res1["supported"])
            self.assertFalse(res1["save_in_root"])
            self.assertEqual([s["name"] for s in res1["saves"]], ["AutoSave01.rvdata2", "Save01.rvdata2"])
            kinds1 = {s["name"]: s["kind"] for s in res1["saves"]}
            self.assertEqual(kinds1["AutoSave01.rvdata2"], "autosave")
            self.assertEqual(kinds1["Save01.rvdata2"], "save")

            res1_no_auto = detect_save_targets(g1, include_autosave=False, include_system_save=True)
            self.assertEqual([s["name"] for s in res1_no_auto["saves"]], ["Save01.rvdata2", "SystemSave.rvdata2"])

            # 2. VX Ace 根布局
            g2 = base / "vxace_root"
            _create_vxace_game(g2, save_in_root=True)
            (g2 / "Save02.rvdata2").write_bytes(_make_vxace_save_bytes(40))
            (g2 / "AutoSave.rvdata2").write_bytes(_make_vxace_save_bytes(50))
            (g2 / "SystemSave01.rvdata2").write_bytes(_make_vxace_save_bytes(60))

            res2 = detect_save_targets(g2)
            self.assertEqual(res2["engine"], "vxace")
            self.assertTrue(res2["save_in_root"])
            self.assertEqual(Path(res2["save_dir"]), g2.resolve())
            self.assertEqual([s["name"] for s in res2["saves"]], ["AutoSave.rvdata2", "Save02.rvdata2"])

            # 3. 未解包 .rgss3a VX Ace 游戏
            g3 = base / "vxace_enc"
            s3 = _create_vxace_game(g3, save_in_root=False, encrypted_only=True)
            (s3 / "Save01.rvdata2").write_bytes(_make_vxace_save_bytes(70))
            res3 = detect_save_targets(g3)
            self.assertEqual(res3["engine"], "vxace")
            self.assertEqual(res3["save_count"], 1)

    def test_detect_mv_and_mz_layouts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # MV www/save/
            mv_www = base / "mv_www"
            mv_save = _create_mv_game(mv_www, use_www=True)
            (mv_save / "file1.rpgsave").write_text("mv-save-1", encoding="utf-8")
            (mv_save / "file0.rpgsave").write_text("mv-auto-0", encoding="utf-8")
            (mv_save / "config.rpgsave").write_text("cfg", encoding="utf-8")
            (mv_save / "global.rpgsave").write_text("glb", encoding="utf-8")

            r_mv = detect_save_targets(mv_www)
            self.assertEqual(r_mv["engine"], "mv")
            self.assertFalse(r_mv["save_in_root"])
            self.assertEqual([s["name"] for s in r_mv["saves"]], ["file0.rpgsave", "file1.rpgsave"])

            r_mv_sys = detect_save_targets(mv_www, include_autosave=False, include_system_save=True)
            self.assertEqual(
                [s["name"] for s in r_mv_sys["saves"]],
                ["config.rpgsave", "file1.rpgsave", "global.rpgsave"],
            )

            # MV 扁平 save/
            mv_flat = base / "mv_flat"
            mv_flat_save = _create_mv_game(mv_flat, use_www=False)
            (mv_flat_save / "file1.rpgsave").write_text("mv-flat-1", encoding="utf-8")
            r_mv_flat = detect_save_targets(mv_flat)
            self.assertEqual(r_mv_flat["engine"], "mv")
            self.assertEqual(r_mv_flat["save_count"], 1)

            # MZ save/
            mz_dir = base / "mz_game"
            mz_save = _create_mz_game(mz_dir)
            (mz_save / "file0.rmmzsave").write_bytes(b"mz-auto")
            (mz_save / "file1.rmmzsave").write_bytes(b"mz-slot1")
            (mz_save / "config.rmmzsave").write_bytes(b"mz-cfg")
            (mz_save / "global.rmmzsave").write_bytes(b"mz-glb")

            r_mz = detect_save_targets(mz_dir)
            self.assertEqual(r_mz["engine"], "mz")
            self.assertEqual([s["name"] for s in r_mz["saves"]], ["file0.rmmzsave", "file1.rmmzsave"])
            self.assertEqual(r_mz["saves"][0]["kind"], "autosave")
            self.assertEqual(r_mz["saves"][1]["kind"], "save")

            r_mz_no_auto = detect_save_targets(mz_dir, include_autosave=False)
            self.assertEqual([s["name"] for s in r_mz_no_auto["saves"]], ["file1.rmmzsave"])

            # 未知目录
            unknown = base / "empty"
            unknown.mkdir()
            r_unk = detect_save_targets(unknown)
            self.assertEqual(r_unk["engine"], "unknown")
            self.assertFalse(r_unk["supported"])
            self.assertEqual(r_unk["saves"], [])

    def test_unc_device_and_symlink_or_junction_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            game = base / "game"
            _create_vxace_game(game, save_in_root=False)
            backups = base / "backups"

            for bad in (
                r"\\127.0.0.1\share\game",
                "//server/share/game",
                r"\\.\PhysicalDrive0",
                r"\\?\C:\Windows",
                r"\\?\UNC\server\share",
                "",
                "   ",
                "bad\x00path",
            ):
                with self.subTest(bad=bad):
                    with self.assertRaises(SaveBackupError):
                        detect_save_targets(bad)
                    with self.assertRaises(SaveBackupError):
                        SaveAutoBackupStore(game, bad)

            # backup_root 严禁落入 game_dir / _versions 或包含 game_dir
            for bad_backup in (
                game,
                game / "_versions",
                game / "Save" / "_versions",
                game / "Data" / "_versions",
                game / "Save",
                base,  # 包含 game_dir 的父目录
            ):
                with self.subTest(bad_backup=str(bad_backup)):
                    with self.assertRaises(SaveBackupError) as ctx:
                        SaveAutoBackupStore(game, bad_backup)
                    self.assertEqual(ctx.exception.code, "invalid_backup_root")

            # 真实目录 Junction / Symlink 拦截（game_dir、Save/、backup_root、backup_root 父级）
            link_game = base / "game_link"
            if _create_dir_link_or_junction(game, link_game):
                try:
                    with self.assertRaises(SaveBackupError) as ctx:
                        detect_save_targets(link_game)
                    self.assertEqual(ctx.exception.code, "symlink_not_allowed")

                    with self.assertRaises(SaveBackupError) as ctx_b:
                        SaveAutoBackupStore(game, link_game / "nested_backups")
                    self.assertEqual(ctx_b.exception.code, "symlink_not_allowed")
                finally:
                    os.rmdir(link_game) if os.name == "nt" else os.unlink(link_game)

            # Save/ 目录为 junction 时拒绝
            external_save = base / "external_save"
            external_save.mkdir()
            (external_save / "Save01.rvdata2").write_bytes(_make_vxace_save_bytes(1))
            game_sym_save = base / "game_sym_save"
            (game_sym_save / "Data").mkdir(parents=True)
            (game_sym_save / "Data" / "System.rvdata2").write_bytes(_make_vxace_system_bytes())
            link_save = game_sym_save / "Save"
            if _create_dir_link_or_junction(external_save, link_save):
                try:
                    with self.assertRaises(SaveBackupError) as ctx_s:
                        detect_save_targets(game_sym_save)
                    self.assertEqual(ctx_s.exception.code, "symlink_not_allowed")
                finally:
                    os.rmdir(link_save) if os.name == "nt" else os.unlink(link_save)

            # 存档目录内单个软链文件被安全跳过（绝不读取）
            save_file = game / "Save" / "Save01.rvdata2"
            save_file.write_bytes(_make_vxace_save_bytes(1))
            fake_sym = game / "Save" / "Save02.rvdata2"
            fake_sym.write_bytes(_make_vxace_save_bytes(2))
            orig_is_symlink = Path.is_symlink

            def fake_is_symlink(self_path: Path) -> bool:
                if self_path.name == "Save02.rvdata2":
                    return True
                return orig_is_symlink(self_path)

            with patch.object(Path, "is_symlink", fake_is_symlink):
                detected = detect_save_targets(game)
            self.assertEqual([s["name"] for s in detected["saves"]], ["Save01.rvdata2"])
            self.assertEqual(detected["skipped_symlinks"], ["Save02.rvdata2"])

            # 正常初始化严格不创建 backup_root
            store = SaveAutoBackupStore(game, backups)
            self.assertFalse(backups.exists())
            self.assertEqual(store.status()["snapshot_count"], 0)
            self.assertFalse(backups.exists())


class TestSaveAutoBackupStore(unittest.TestCase):
    def test_disabled_default_is_zero_write_and_dedup_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            game = base / "vxace"
            save_dir = _create_vxace_game(game, save_in_root=False)
            backups = base / "backups"

            s1 = save_dir / "Save01.rvdata2"
            auto1 = save_dir / "AutoSave01.rvdata2"
            s1.write_bytes(_make_vxace_save_bytes(100, "v1"))
            auto1.write_bytes(_make_vxace_save_bytes(105, "a1"))

            # 默认 enabled=False：初始化、status、list_snapshots、scan_once(force=False)、prune 全部 0 写盘
            store = SaveAutoBackupStore(game, backups)
            self.assertFalse(store.policy.enabled)
            r0 = store.scan_once(force=False)
            self.assertFalse(r0["scanned"])
            self.assertEqual(r0["created_count"], 0)
            self.assertEqual(store.list_snapshots(), [])
            self.assertEqual(store.prune()["pruned_count"], 0)
            self.assertFalse(backups.exists())
            self.assertFalse((game / "_versions").exists())
            self.assertFalse((save_dir / "_versions").exists())

            # 启用后首次扫描：创建 2 份快照（Save01 + AutoSave01），且仍不碰 game_dir/_versions/
            store.update_policy({"enabled": True})
            r1 = store.scan_once(force=False)
            self.assertTrue(r1["scanned"])
            self.assertEqual(r1["created_count"], 2)
            self.assertEqual(r1["skipped_unchanged"], 0)
            self.assertFalse((game / "_versions").exists())
            self.assertFalse((save_dir / "_versions").exists())

            # 第二轮未修改：走纯 os.stat 快速路径，零 read_bytes 且 0 写盘
            with patch.object(Path, "read_bytes", side_effect=AssertionError("should not read unchanged save")):
                r2 = store.scan_once(force=False)
            self.assertEqual(r2["created_count"], 0)
            self.assertEqual(r2["skipped_unchanged"], 2)

            # 仅改 mtime（内容未变）：经 SHA-256 去重仍 0 写盘
            cur_st = s1.stat()
            os.utime(s1, ns=(cur_st.st_atime_ns, cur_st.st_mtime_ns + 5_000_000_000))
            r3 = store.scan_once(force=False)
            self.assertEqual(r3["created_count"], 0)
            self.assertEqual(r3["skipped_unchanged"], 2)
            self.assertEqual(len(store.list_snapshots()), 2)

            # 模拟进程重启后新实例冷启动：按磁盘已有快照 SHA-256 去重仍 0 写盘
            restarted = SaveAutoBackupStore(game, backups, policy={"enabled": True})
            r_cold = restarted.scan_once(force=False)
            self.assertEqual(r_cold["created_count"], 0)
            self.assertEqual(r_cold["skipped_unchanged"], 2)

            # 修改 AutoSave01 内容，形成 AutoSave 历史链
            auto1.write_bytes(_make_vxace_save_bytes(200, "a2"))
            r4 = restarted.scan_once(force=False)
            self.assertEqual(r4["created_count"], 1)
            self.assertEqual(r4["created"][0]["save_name"], "AutoSave01.rvdata2")

            auto_snaps = restarted.list_snapshots(save_name="AutoSave01.rvdata2")
            self.assertEqual(len(auto_snaps), 2)
            self.assertGreaterEqual(auto_snaps[0]["created_ns"], auto_snaps[1]["created_ns"])

            # 坏掉的半截 .rvdata2 跳过不落盘，不连累健康存档
            corrupt = save_dir / "Save99.rvdata2"
            corrupt.write_bytes(b"\x04\x08broken_truncated_payload")
            s1.write_bytes(_make_vxace_save_bytes(300, "v2"))
            r5 = restarted.scan_once(force=False)
            self.assertEqual(r5["created_count"], 1)
            self.assertEqual(r5["created"][0]["save_name"], "Save01.rvdata2")
            self.assertEqual(
                r5["skipped_invalid"],
                [{"save_name": "Save99.rvdata2", "error": "invalid_marshal"}],
            )

    def test_rolling_prune_by_count_and_total_mb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mv_game = base / "mv_game"
            save_dir = _create_mv_game(mv_game, use_www=True)
            backups = base / "backups_count"

            # 1. 按份数裁剪：max_snapshots=3，连拍 5 份后仅留最新 3 份
            store = SaveAutoBackupStore(
                mv_game,
                backups,
                policy=SaveBackupPolicy(enabled=True, max_snapshots=3, max_total_mb=128),
            )
            f1 = save_dir / "file1.rpgsave"
            seen_ids: list[str] = []
            for idx in range(5):
                f1.write_text(f"payload-version-{idx}-" + ("x" * idx), encoding="utf-8")
                rec = store.scan_once(force=True, reason="manual")
                self.assertEqual(rec["created_count"], 1)
                seen_ids.append(rec["created"][0]["snapshot_id"])

            remaining = store.list_snapshots(limit=50)
            self.assertEqual(len(remaining), 3)
            self.assertEqual([s["snapshot_id"] for s in remaining], list(reversed(seen_ids[-3:])))
            # 被裁剪的最旧快照目录已从磁盘清理
            self.assertFalse((backups / "snapshots" / seen_ids[0]).exists())
            self.assertFalse((backups / "snapshots" / seen_ids[1]).exists())

            # 2. 按总容量裁剪：max_total_mb=8，写入 4 份 3 MiB 存档（共 12 MiB > 8 MiB），应裁剪至 <= 8 MiB（留 2 份 = 6 MiB）
            backups_mb = base / "backups_mb"
            store_mb = SaveAutoBackupStore(
                mv_game,
                backups_mb,
                policy=SaveBackupPolicy(enabled=True, max_snapshots=20, max_total_mb=8),
            )
            three_mib = 3 * 1024 * 1024
            for idx in range(4):
                payload = bytes([65 + idx]) * three_mib
                f1.write_bytes(payload)
                store_mb.scan_once(force=True, reason="manual")

            st_mb = store_mb.status()
            self.assertEqual(st_mb["snapshot_count"], 2)
            self.assertLessEqual(st_mb["total_bytes"], 8 * 1024 * 1024)


class TestSafeRestoreAndIntegrity(unittest.TestCase):
    def test_vxace_restore_dry_run_pre_restore_and_root_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            game = base / "vxace_root"
            _create_vxace_game(game, save_in_root=True)
            backups = base / "backups"

            save_path = game / "Save01.rvdata2"
            v1_bytes = _make_vxace_save_bytes(111, "v1")
            v2_bytes = _make_vxace_save_bytes(222, "v2")
            save_path.write_bytes(v1_bytes)

            store = SaveAutoBackupStore(game, backups, policy={"enabled": True})
            snap1_id = store.scan_once()["created"][0]["snapshot_id"]

            save_path.write_bytes(v2_bytes)
            snap2_id = store.scan_once()["created"][0]["snapshot_id"]
            self.assertNotEqual(snap1_id, snap2_id)

            # dry_run=True 严格零写盘
            dry = store.restore_snapshot(snap1_id, dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertFalse(dry["restored"])
            self.assertTrue(dry["will_create_pre_restore"])
            self.assertEqual(save_path.read_bytes(), v2_bytes)
            self.assertEqual(len(store.list_snapshots()), 2)

            # 真实恢复 snap1：自动生成 pre_restore 快照 + 原子替换回 v1
            res = store.restore_snapshot(snap1_id, dry_run=False)
            self.assertTrue(res["ok"])
            self.assertTrue(res["restored"])
            self.assertEqual(save_path.read_bytes(), v1_bytes)
            pre_id = res["pre_restore_snapshot_id"]
            self.assertIsNotNone(pre_id)
            self.assertFalse((game / "_versions").exists())

            # 紧接着扫一轮不会把刚恢复的 v1 重复再备一份
            after_scan = store.scan_once()
            self.assertEqual(after_scan["created_count"], 0)

            # 可以利用 pre_restore 快照一键撤销回到 v2
            undo = store.restore_snapshot(str(pre_id), dry_run=False)
            self.assertTrue(undo["restored"])
            self.assertEqual(save_path.read_bytes(), v2_bytes)

            # 即使游戏把当前存档写烂成乱码，也能成功恢复健康快照 snap1
            save_path.write_bytes(b"\x00corrupt_crash_bytes")
            rescued = store.restore_snapshot(snap1_id, dry_run=False)
            self.assertTrue(rescued["restored"])
            self.assertEqual(save_path.read_bytes(), v1_bytes)

    def test_mv_and_mz_restore_and_missing_save_dir_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mz_game = base / "mz"
            mz_save = _create_mz_game(mz_game)
            backups = base / "mz_backups"

            f1 = mz_save / "file1.rmmzsave"
            f1.write_bytes(b"mz-content-v1")
            store = SaveAutoBackupStore(mz_game, backups)
            snap_id = store.scan_once(force=True, reason="manual")["created"][0]["snapshot_id"]

            # 模拟玩家误删整个 save/ 目录，安全恢复重建并还原文件
            f1.unlink()
            mz_save.rmdir()
            res = store.restore_snapshot(snap_id, dry_run=False)
            self.assertTrue(res["restored"])
            self.assertIsNone(res["pre_restore_snapshot_id"])
            self.assertEqual((mz_game / "save" / "file1.rmmzsave").read_bytes(), b"mz-content-v1")

            # MV www/save/ 布局端到端备份、恢复与 pre_restore 留底
            mv_game = base / "mv"
            mv_save = _create_mv_game(mv_game, use_www=True)
            mv_backups = base / "mv_backups"
            mv_file = mv_save / "file1.rpgsave"
            mv_file.write_text("mv-v1", encoding="utf-8")
            mv_store = SaveAutoBackupStore(mv_game, mv_backups, policy={"enabled": True})
            mv_s1 = mv_store.scan_once()["created"][0]["snapshot_id"]
            mv_file.write_text("mv-v2", encoding="utf-8")
            mv_store.scan_once()

            mv_res = mv_store.restore_snapshot(mv_s1, dry_run=False)
            self.assertTrue(mv_res["restored"])
            self.assertEqual(mv_res["target_rel_path"], "www/save/file1.rpgsave")
            self.assertIsNotNone(mv_res["pre_restore_snapshot_id"])
            self.assertEqual(mv_file.read_text(encoding="utf-8"), "mv-v1")

            # 恢复目标目录被替换为真实 Junction 时必须拦截
            outside_dir = base / "outside_dir"
            outside_dir.mkdir()
            mv_file.unlink()
            mv_save.rmdir()
            if _create_dir_link_or_junction(outside_dir, mv_save):
                try:
                    with self.assertRaises(SaveBackupError) as ctx_j:
                        mv_store.restore_snapshot(mv_s1, dry_run=False)
                    self.assertEqual(ctx_j.exception.code, "symlink_not_allowed")
                    self.assertFalse((outside_dir / "file1.rpgsave").exists())
                finally:
                    os.rmdir(mv_save) if os.name == "nt" else os.unlink(mv_save)

    def test_restore_blocks_corrupt_sha256_invalid_marshal_and_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve(strict=True)
            game = base / "vxace"
            save_dir = _create_vxace_game(game, save_in_root=False)
            backups = base / "backups"

            save_path = save_dir / "Save01.rvdata2"
            orig_bytes = _make_vxace_save_bytes(500, "healthy")
            save_path.write_bytes(orig_bytes)

            store = SaveAutoBackupStore(game, backups, policy={"enabled": True})
            snap_id = store.scan_once()["created"][0]["snapshot_id"]
            snap_dir = backups / "snapshots" / snap_id
            payload_file = snap_dir / "Save01.rvdata2"
            manifest_file = snap_dir / "manifest.json"

            # 非法 snapshot_id / 不存在 / dry_run 非 bool
            for bad_id in ("", "../escape", "a/b", ".hidden", "snap:1"):
                with self.assertRaises(SaveBackupError):
                    store.restore_snapshot(bad_id)
            with self.assertRaises(SaveBackupError) as ctx_miss:
                store.restore_snapshot("20261225_000000_0000000000000000001_watch")
            self.assertEqual(ctx_miss.exception.code, "snapshot_not_found")
            with self.assertRaises(SaveBackupError):
                store.restore_snapshot(snap_id, dry_run=1)  # type: ignore[arg-type]

            # 1. 篡改备份文件字节触发 SHA-256 拦截
            payload_file.write_bytes(_make_vxace_save_bytes(999, "tampered"))
            with self.assertRaises(SaveBackupError) as ctx_sha:
                store.restore_snapshot(snap_id)
            self.assertEqual(ctx_sha.exception.code, "sha256_mismatch")
            self.assertEqual(save_path.read_bytes(), orig_bytes)

            # 2. 写入非 Marshal 4.8 损坏字节并伪造 manifest 的 size + sha256，仍被 parse_all_chunks 拦截
            bad_rvdata = b"NOT_A_VALID_RUBY_MARSHAL_STREAM"
            payload_file.write_bytes(bad_rvdata)
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            manifest["size"] = len(bad_rvdata)
            manifest["sha256"] = hashlib.sha256(bad_rvdata).hexdigest()
            manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

            with self.assertRaises(SaveBackupError) as ctx_marshal:
                store.restore_snapshot(snap_id)
            self.assertEqual(ctx_marshal.exception.code, "invalid_marshal")
            self.assertEqual(save_path.read_bytes(), orig_bytes)

            # 3. 篡改 manifest save_name 进行路径穿越被拦截
            manifest["save_name"] = "../escaped.rvdata2"
            manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(SaveBackupError):
                store.restore_snapshot(snap_id)

            # 4. 恢复合法快照但恢复目标本身变成 symlink 时必须拦截
            payload_file.write_bytes(orig_bytes)
            manifest["save_name"] = "Save01.rvdata2"
            manifest["size"] = len(orig_bytes)
            manifest["sha256"] = hashlib.sha256(orig_bytes).hexdigest()
            manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

            orig_is_symlink = Path.is_symlink

            def fake_target_symlink(self_path: Path) -> bool:
                if self_path == save_path:
                    return True
                return orig_is_symlink(self_path)

            with patch.object(Path, "is_symlink", fake_target_symlink):
                with self.assertRaises(SaveBackupError) as ctx_sym:
                    store.restore_snapshot(snap_id)
            self.assertEqual(ctx_sym.exception.code, "symlink_not_allowed")


class TestSaveBackupWatcher(unittest.TestCase):
    def test_disabled_starts_no_thread_and_context_stop_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            game_a = base / "game_a"
            save_a = _create_vxace_game(game_a, save_in_root=False)
            (save_a / "Save01.rvdata2").write_bytes(_make_vxace_save_bytes(10))
            backups_a = base / "backups_a"

            with SaveBackupWatcher() as watcher:
                self.assertEqual(_watcher_threads(), [])
                self.assertFalse(watcher.get_status()["running"])

                st = watcher.configure_game(game_a, backups_a, SaveBackupPolicy(enabled=False))
                self.assertFalse(st["enabled"])
                self.assertFalse(st["watcher_running"])
                self.assertEqual(_watcher_threads(), [])
                self.assertFalse(backups_a.exists())

                # 手动 run_now(force=True) 生效且仍不起后台线程
                rec = watcher.run_now(game_a, force=True)
                self.assertEqual(rec["created_count"], 1)
                self.assertEqual(_watcher_threads(), [])

                # 参数严格类型校验与未注册游戏报错
                store_a = watcher.get_store(game_a)
                with self.assertRaises(SaveBackupError):
                    store_a.list_snapshots(limit=True)  # type: ignore[arg-type]
                with self.assertRaises(SaveBackupError):
                    store_a.list_snapshots(limit=-1)
                with self.assertRaises(SaveBackupError):
                    store_a.list_snapshots(save_name="../Save01.rvdata2")
                with self.assertRaises(SaveBackupError):
                    store_a.scan_once(force=1)  # type: ignore[arg-type]
                with self.assertRaises(SaveBackupError):
                    watcher.run_now(game_a, force=1)  # type: ignore[arg-type]
                with self.assertRaises(SaveBackupError):
                    watcher.stop(timeout=True)  # type: ignore[arg-type]
                unregistered = base / "unregistered_game"
                unregistered.mkdir()
                with self.assertRaises(SaveBackupError) as ctx_unreg:
                    watcher.get_status(unregistered)
                self.assertEqual(ctx_unreg.exception.code, "game_not_configured")
                with self.assertRaises(SaveBackupError) as ctx_run_unreg:
                    watcher.run_now(unregistered)
                self.assertEqual(ctx_run_unreg.exception.code, "game_not_configured")

            # 退出上下文后再幂等 stop 多次无异常且无线程残留
            watcher.stop()
            watcher.stop()
            self.assertEqual(_watcher_threads(), [])
            self.assertTrue(watcher.get_status()["stopped"])
            with self.assertRaises(SaveBackupError) as ctx_stopped:
                watcher.configure_game(game_a, backups_a, {"enabled": True})
            self.assertEqual(ctx_stopped.exception.code, "watcher_stopped")

    def test_multi_game_polling_and_clean_auto_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            game_vx = base / "game_vx"
            save_vx = _create_vxace_game(game_vx, save_in_root=False)
            (save_vx / "Save01.rvdata2").write_bytes(_make_vxace_save_bytes(10, "vx1"))
            backups_vx = base / "backups_vx"

            game_mz = base / "game_mz"
            save_mz = _create_mz_game(game_mz)
            (save_mz / "file1.rmmzsave").write_bytes(b"mz-v1")
            backups_mz = base / "backups_mz"

            factory_calls: list[Path] = []

            def custom_factory(
                gdir: Path, broot: Path, *, policy: SaveBackupPolicy
            ) -> SaveAutoBackupStore:
                factory_calls.append(gdir)
                return SaveAutoBackupStore(gdir, broot, policy=policy)

            with SaveBackupWatcher(store_factory=custom_factory) as watcher:
                watcher.configure_game(
                    game_vx,
                    backups_vx,
                    SaveBackupPolicy(enabled=True, interval_sec=1.0),
                )
                watcher.configure_game(
                    game_mz,
                    backups_mz,
                    SaveBackupPolicy(enabled=True, interval_sec=1.0),
                )
                self.assertEqual(len(factory_calls), 2)
                self.assertEqual(len(_watcher_threads()), 1)

                # 等待首轮自动扫描为两款游戏各拍 1 份快照
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    st_all = watcher.get_status()
                    g_vx_st = st_all["games"][str(game_vx.resolve())]
                    g_mz_st = st_all["games"][str(game_mz.resolve())]
                    if g_vx_st["snapshot_count"] >= 1 and g_mz_st["snapshot_count"] >= 1:
                        break
                    time.sleep(0.05)

                self.assertGreaterEqual(watcher.get_status(game_vx)["snapshot_count"], 1)
                self.assertGreaterEqual(watcher.get_status(game_mz)["snapshot_count"], 1)

                # 修改 MZ 存档，等待下一轮轮询自动捕获
                (save_mz / "file1.rmmzsave").write_bytes(b"mz-v2-changed")
                deadline2 = time.monotonic() + 4.0
                while time.monotonic() < deadline2:
                    if watcher.get_status(game_mz)["snapshot_count"] >= 2:
                        break
                    time.sleep(0.05)
                self.assertEqual(watcher.get_status(game_mz)["snapshot_count"], 2)

                # 关闭 game_vx 并移除 game_mz 后，全部启用游戏清零，后台线程自动回收
                watcher.configure_game(game_vx, backups_vx, {"enabled": False})
                self.assertEqual(len(_watcher_threads()), 1)
                self.assertTrue(watcher.remove_game(game_mz))
                self.assertFalse(watcher.remove_game(game_mz))
                self.assertEqual(_watcher_threads(), [])
                self.assertFalse(watcher.get_status()["running"])

            self.assertEqual(_watcher_threads(), [])


def _make_rich_vxace_save_bytes(
    *,
    playtime_s: str = "01:10:00",
    frame_count: int = 42000,
    gold: int = 100,
    map_id: int = 1,
    x: int = 5,
    y: int = 6,
    actor_level: int = 10,
    switches: list[object] | None = None,
    variables: list[object] | None = None,
    items: dict[int, int] | None = None,
    weapons: dict[int, int] | None = None,
    armors: dict[int, int] | None = None,
) -> bytes:
    header = {
        RubySymbol("playtime_s"): playtime_s,
        RubySymbol("frame_count"): frame_count,
    }
    contents = {
        RubySymbol("system"): RubyObject("Game_System", {"@version_id": 1}),
        RubySymbol("switches"): RubyObject(
            "Game_Switches",
            {"@data": switches if switches is not None else [None, False, False, False]},
        ),
        RubySymbol("variables"): RubyObject(
            "Game_Variables",
            {"@data": variables if variables is not None else [None, 0, 0, 0]},
        ),
        RubySymbol("actors"): RubyObject(
            "Game_Actors",
            {
                "@data": [
                    None,
                    RubyObject(
                        "Game_Actor",
                        {
                            "@actor_id": 1,
                            "@name": "Hero",
                            "@nickname": "",
                            "@class_id": 1,
                            "@level": actor_level,
                            "@hp": 100,
                            "@mp": 50,
                        },
                    ),
                ]
            },
        ),
        RubySymbol("party"): RubyObject(
            "Game_Party",
            {
                "@gold": gold,
                "@steps": 100,
                "@actors": [1],
                "@items": items if items is not None else {},
                "@weapons": weapons if weapons is not None else {},
                "@armors": armors if armors is not None else {},
            },
        ),
        RubySymbol("map"): RubyObject("Game_Map", {"@map_id": map_id}),
        RubySymbol("player"): RubyObject(
            "Game_Player",
            {"@x": x, "@y": y, "@transferring": False},
        ),
    }
    return dump_marshal_chunks([header, contents])


class TestDiffSnapshots(unittest.TestCase):
    def test_vxace_diff_snapshot_vs_snapshot_and_vs_current(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            game = base / "vxace"
            save_dir = _create_vxace_game(game, save_in_root=False)
            backups = base / "backups"

            # 补充数据库名称映射以验证名称解析
            (game / "Data" / "System.rvdata2").write_bytes(
                dump_marshal(
                    RubyObject(
                        "RPG::System",
                        {
                            "@game_title": "Diff Test",
                            "@switches": [None, "BossDefeated", "DoorOpen", "SecretFlag"],
                            "@variables": [None, "KillCount", "Score", "QuestStage"],
                        },
                    )
                )
            )
            (game / "Data" / "MapInfos.rvdata2").write_bytes(
                dump_marshal(
                    {
                        1: RubyObject("RPG::MapInfo", {"@name": "Town", "@parent_id": 0, "@order": 1}),
                        2: RubyObject("RPG::MapInfo", {"@name": "Dungeon", "@parent_id": 0, "@order": 2}),
                    }
                )
            )
            (game / "Data" / "Items.rvdata2").write_bytes(
                dump_marshal(
                    [
                        None,
                        RubyObject("RPG::Item", {"@id": 1, "@name": "Potion", "@price": 50}),
                        RubyObject("RPG::Item", {"@id": 2, "@name": "Elixir", "@price": 500}),
                    ]
                )
            )

            save_path = save_dir / "Save01.rvdata2"
            save_path.write_bytes(
                _make_rich_vxace_save_bytes(
                    playtime_s="01:00:00",
                    frame_count=36000,
                    gold=100,
                    map_id=1,
                    x=5,
                    y=6,
                    actor_level=10,
                    switches=[None, False, True, False],
                    variables=[None, 3, 100, 1],
                    items={1: 2},
                    weapons={1: 1},
                )
            )
            store = SaveAutoBackupStore(game, backups, policy={"enabled": True})
            snap_a = store.scan_once()["created"][0]["snapshot_id"]

            # 相同字节对比：snap_a vs 当前档
            same = store.diff_snapshots(snap_a)
            self.assertTrue(same["ok"])
            self.assertEqual(same["mode"], "snapshot_vs_current")
            self.assertTrue(same["same_bytes"])
            self.assertEqual(same["size_delta"], 0)
            self.assertTrue(same["sha256"]["same"])
            self.assertTrue(same["semantic_available"])
            self.assertEqual(same["gold_delta"], 0)
            self.assertFalse(same["has_semantic_changes"])
            self.assertEqual(same["header"]["a"]["lead_level"], 10)
            self.assertEqual(same["location"]["a"]["map_id"], 1)

            # 更新存档并拍快照 B
            save_path.write_bytes(
                _make_rich_vxace_save_bytes(
                    playtime_s="02:15:30",
                    frame_count=81300,
                    gold=350,
                    map_id=2,
                    x=12,
                    y=18,
                    actor_level=13,
                    switches=[None, True, True, True],
                    variables=[None, 10, 100, 2],
                    items={1: 5, 2: 1},
                    weapons={1: 1},
                    armors={3: 2},
                )
            )
            snap_b = store.scan_once()["created"][0]["snapshot_id"]

            # 快照 A vs 快照 B
            diff_ab = store.diff_snapshots(snap_a, snap_b)
            self.assertEqual(diff_ab["mode"], "snapshot_vs_snapshot")
            self.assertFalse(diff_ab["same_bytes"])
            self.assertFalse(diff_ab["sha256"]["same"])
            self.assertTrue(diff_ab["semantic_available"])
            self.assertTrue(diff_ab["has_semantic_changes"])
            self.assertEqual(diff_ab["header"]["a"]["playtime_s"], "01:00:00")
            self.assertEqual(diff_ab["header"]["b"]["playtime_s"], "02:15:30")
            self.assertEqual(diff_ab["header"]["lead_level_delta"], 3)
            self.assertEqual(diff_ab["location"]["a"]["map_id"], 1)
            self.assertEqual(diff_ab["location"]["b"]["map_id"], 2)
            self.assertEqual(diff_ab["location"]["b"]["map_name"], "Dungeon")
            self.assertEqual(diff_ab["location"]["b"]["x"], 12)
            self.assertEqual(diff_ab["location"]["b"]["y"], 18)
            self.assertTrue(diff_ab["location"]["changed"])
            self.assertEqual(diff_ab["gold_delta"], 250)

            self.assertEqual(
                [(s["id"], s["name"], s["before"], s["after"]) for s in diff_ab["switches_changed"]],
                [(1, "BossDefeated", False, True), (3, "SecretFlag", False, True)],
            )
            self.assertEqual(
                [(v["id"], v["name"], v["delta"]) for v in diff_ab["variables_changed"]],
                [(1, "KillCount", 7), (3, "QuestStage", 1)],
            )
            self.assertEqual(
                [(it["kind"], it["id"], it["name"], it["delta"]) for it in diff_ab["items_changed"]],
                [
                    ("items", 1, "Potion", 3),
                    ("items", 2, "Elixir", 1),
                    ("armors", 3, "", 2),
                ],
            )

            # max_changes 截断保护
            diff_cap = store.diff_snapshots(snap_a, snap_b, max_changes=1)
            self.assertEqual(len(diff_cap["switches_changed"]), 1)
            self.assertEqual(diff_cap["switches_changed_total"], 2)
            self.assertTrue(diff_cap["switches_truncated"])
            self.assertEqual(len(diff_cap["items_changed"]), 1)
            self.assertEqual(diff_cap["items_changed_total"], 3)
            self.assertTrue(diff_cap["items_truncated"])

            # 快照 A vs 再次改动后的当前存档（未再拍快照）
            save_path.write_bytes(
                _make_rich_vxace_save_bytes(
                    playtime_s="03:00:00",
                    gold=500,
                    map_id=2,
                    x=20,
                    y=21,
                    actor_level=15,
                )
            )
            diff_cur = store.diff_snapshots(snap_a, None)
            self.assertEqual(diff_cur["mode"], "snapshot_vs_current")
            self.assertEqual(diff_cur["gold_delta"], 400)
            self.assertEqual(diff_cur["header"]["lead_level_delta"], 5)
            self.assertEqual(diff_cur["location"]["b"]["x"], 20)

            # 当前存档写坏时优雅降级返回字节差不抛异常
            save_path.write_bytes(b"BROKEN_MARSHAL_CRASH_BYTES")
            diff_corrupt = store.diff_snapshots(snap_a)
            self.assertTrue(diff_corrupt["ok"])
            self.assertFalse(diff_corrupt["same_bytes"])
            self.assertFalse(diff_corrupt["semantic_available"])
            self.assertIn("semantic_error", diff_corrupt)

            # 当前存档被删除时优雅返回 current_save_missing=True
            save_path.unlink()
            diff_missing = store.diff_snapshots(snap_a)
            self.assertTrue(diff_missing["ok"])
            self.assertTrue(diff_missing["current_save_missing"])
            self.assertFalse(diff_missing["b"]["exists"])
            self.assertIsNone(diff_missing["sha256"]["b"])
            self.assertFalse(diff_missing["same_bytes"])

    def test_mv_and_mz_diff_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # MV
            mv_game = base / "mv"
            mv_save = _create_mv_game(mv_game, use_www=True)
            mv_backups = base / "mv_backups"
            f_mv = mv_save / "file1.rpgsave"
            f_mv.write_bytes(b"mv-save-v1")
            mv_store = SaveAutoBackupStore(mv_game, mv_backups, policy={"enabled": True})
            mv_s1 = mv_store.scan_once()["created"][0]["snapshot_id"]

            f_mv.write_bytes(b"mv-save-v2-longer-content")
            mv_s2 = mv_store.scan_once()["created"][0]["snapshot_id"]

            mv_diff = mv_store.diff_snapshots(mv_s1, mv_s2)
            self.assertTrue(mv_diff["ok"])
            self.assertEqual(mv_diff["engine"], "mv")
            self.assertFalse(mv_diff["semantic_available"])
            self.assertFalse(mv_diff["same_bytes"])
            self.assertEqual(mv_diff["size_delta"], len(b"mv-save-v2-longer-content") - len(b"mv-save-v1"))
            self.assertIsNotNone(mv_diff["a"]["mtime"])
            self.assertIsNotNone(mv_diff["b"]["mtime"])
            self.assertIsNotNone(mv_diff["mtime_delta_sec"])

            # MZ vs current
            mz_game = base / "mz"
            mz_save = _create_mz_game(mz_game)
            mz_backups = base / "mz_backups"
            f_mz = mz_save / "file1.rmmzsave"
            f_mz.write_bytes(b"mz-v1")
            mz_store = SaveAutoBackupStore(mz_game, mz_backups, policy={"enabled": True})
            mz_s1 = mz_store.scan_once()["created"][0]["snapshot_id"]

            mz_same = mz_store.diff_snapshots(mz_s1)
            self.assertTrue(mz_same["same_bytes"])
            self.assertEqual(mz_same["size_delta"], 0)
            self.assertEqual(mz_same["engine"], "mz")

            f_mz.write_bytes(b"mz-v2-changed")
            mz_cur = mz_store.diff_snapshots(mz_s1)
            self.assertFalse(mz_cur["same_bytes"])
            self.assertEqual(mz_cur["size_delta"], len(b"mz-v2-changed") - len(b"mz-v1"))

    def test_diff_snapshots_rejects_invalid_ids_tampering_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve(strict=True)
            game = base / "vxace"
            save_dir = _create_vxace_game(game, save_in_root=False)
            backups = base / "backups"
            save_path = save_dir / "Save01.rvdata2"
            save_path.write_bytes(_make_rich_vxace_save_bytes(gold=10))

            store = SaveAutoBackupStore(game, backups, policy={"enabled": True})
            snap_id = store.scan_once()["created"][0]["snapshot_id"]

            for bad_id in ("", "../escape", "a/b", ".hidden", "snap:1", 123):
                with self.subTest(bad_id=bad_id):
                    with self.assertRaises(SaveBackupError) as ctx_a:
                        store.diff_snapshots(bad_id)  # type: ignore[arg-type]
                    self.assertEqual(ctx_a.exception.code, "invalid_snapshot_id")
                    with self.assertRaises(SaveBackupError) as ctx_b:
                        store.diff_snapshots(snap_id, bad_id)  # type: ignore[arg-type]
                    self.assertEqual(ctx_b.exception.code, "invalid_snapshot_id")

            with self.assertRaises(SaveBackupError) as ctx_miss:
                store.diff_snapshots("20261225_000000_0000000000000000001_watch")
            self.assertEqual(ctx_miss.exception.code, "snapshot_not_found")

            with self.assertRaises(SaveBackupError) as ctx_miss_b:
                store.diff_snapshots(snap_id, "20261225_000000_0000000000000000001_watch")
            self.assertEqual(ctx_miss_b.exception.code, "snapshot_not_found")

            for bad_cap in (0, -1, True, 2001):
                with self.assertRaises(SaveBackupError) as ctx_cap:
                    store.diff_snapshots(snap_id, max_changes=bad_cap)  # type: ignore[arg-type]
                self.assertEqual(ctx_cap.exception.code, "invalid_argument")

            # 当前存档变成 symlink 必须拒绝
            orig_is_symlink = Path.is_symlink

            def fake_cur_symlink(self_path: Path) -> bool:
                if self_path == save_path:
                    return True
                return orig_is_symlink(self_path)

            with patch.object(Path, "is_symlink", fake_cur_symlink):
                with self.assertRaises(SaveBackupError) as ctx_sym:
                    store.diff_snapshots(snap_id)
            self.assertEqual(ctx_sym.exception.code, "symlink_not_allowed")

            # 篡改快照载荷触发 SHA-256 拒绝
            payload = backups / "snapshots" / snap_id / "Save01.rvdata2"
            payload.write_bytes(_make_rich_vxace_save_bytes(gold=999))
            with self.assertRaises(SaveBackupError) as ctx_sha:
                store.diff_snapshots(snap_id)
            self.assertEqual(ctx_sha.exception.code, "sha256_mismatch")

    def test_vxace_root_layout_and_zero_write_guarantee(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            game = base / "vxace_root"
            _create_vxace_game(game, save_in_root=True)
            backups = base / "backups"

            save_path = game / "Save01.rvdata2"
            save_path.write_bytes(_make_rich_vxace_save_bytes(gold=50, map_id=1, x=1, y=2))
            store = SaveAutoBackupStore(game, backups, policy={"enabled": False})

            # 未拍任何快照前查询不存在快照：严禁创建 backup_root
            with self.assertRaises(SaveBackupError) as ctx_empty:
                store.diff_snapshots("20261225_000000_0000000000000000001_watch")
            self.assertEqual(ctx_empty.exception.code, "snapshot_not_found")
            self.assertFalse(backups.exists())

            snap_id = store.scan_once(force=True, reason="manual")["created"][0]["snapshot_id"]
            save_path.write_bytes(_make_rich_vxace_save_bytes(gold=120, map_id=4, x=7, y=8))
            before_snaps = store.list_snapshots(limit=50)

            diff_root = store.diff_snapshots(snap_id)
            self.assertTrue(diff_root["ok"])
            self.assertTrue(diff_root["semantic_available"])
            self.assertEqual(diff_root["gold_delta"], 70)
            self.assertEqual(diff_root["location"]["b"]["map_id"], 4)
            self.assertEqual(diff_root["b"]["source_rel_path"], "Save01.rvdata2")
            self.assertEqual(store.list_snapshots(limit=50), before_snaps)


if __name__ == "__main__":
    unittest.main()
