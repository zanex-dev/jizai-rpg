"""jizai-rpg Web 工作台前端插件（ui_plugin/）严格 CSP、Manifest、API 对齐与虚拟 DOM 冒烟测试。"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
UI_PLUGIN_DIR = REPO_ROOT / "jizai_rpg" / "ui_plugin"
MANIFEST_PATH = UI_PLUGIN_DIR / "jizai-ui-plugin.json"
JS_PATH = UI_PLUGIN_DIR / "rpg.js"
CSS_PATH = UI_PLUGIN_DIR / "rpg.css"

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
ALLOWED_EXTS = {".js", ".css", ".json", ".html", ".svg"}

# 与 T04 契约严格对齐的 14 条 REST API 路径
REQUIRED_RPG_API_PATHS: tuple[str, ...] = (
    "/api/rpg/status",
    "/api/rpg/vxace/open",
    "/api/rpg/vxace/database",
    "/api/rpg/vxace/save",
    "/api/rpg/vxace/switches",
    "/api/rpg/vxace/variables",
    "/api/rpg/vxace/diff",
    "/api/rpg/vxace/mutate",
    "/api/rpg/vxace/wash_names",
    "/api/rpg/vxace/sounds",
    "/api/rpg/mvmz/connect",
    "/api/rpg/mvmz/inspect",
    "/api/rpg/mvmz/mutate",
    "/api/rpg/mvmz/jct",
)

# 允许的前端可选能力探测路由（仅当 manifest.api_routes 声明时才调用）
OPTIONAL_CAPABILITY_API_PATHS: frozenset[str] = frozenset(
    {
        "/api/rpg/arm",
        "/api/rpg/disarm",
        "/api/rpg/library",
        "/api/rpg/library/remove",
        "/api/rpg/detect",
        "/api/rpg/vxace/backups",
        "/api/rpg/vxace/restore",
        "/api/rpg/mvmz/scan",
        "/api/rpg/mvmz/launch",
    }
)

# 严格 CSP 零容忍静态扫描模式
FORBIDDEN_CSP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("innerHTML", re.compile(r"\binnerHTML\b")),
    ("outerHTML", re.compile(r"\bouterHTML\b")),
    ("insertAdjacentHTML", re.compile(r"\binsertAdjacentHTML\b")),
    ("document.write", re.compile(r"\bdocument\s*\.\s*write(?:ln)?\b")),
    ("eval()", re.compile(r"\beval\s*\(")),
    ("new Function / Function()", re.compile(r"\b(?:new\s+)?Function\s*\(")),
    ("inline <style> tag", re.compile(r"(?i)<\s*style\b")),
    ("inline <script> tag", re.compile(r"(?i)<\s*script\b")),
    ("inline style= attribute", re.compile(r"(?i)\bstyle\s*=")),
    ("element.style direct access", re.compile(r"\.\s*style\b")),
    ("setAttribute('style', ...)", re.compile(r"""setAttribute\s*\(\s*['"]style['"]""")),
    ("javascript: URI", re.compile(r"(?i)\bjavascript\s*:")),
    ("data: URI", re.compile(r"(?i)\bdata\s*:")),
    ("external http(s):// URL", re.compile(r"(?i)\bhttps?://")),
    ("protocol-relative external URL", re.compile(r"(?<!:)//[a-zA-Z0-9-]+\.[a-zA-Z]{2,}")),
    ("non-loopback ws(s):// URL", re.compile(r"(?i)\bwss?://(?!127\.0\.0\.1\b|localhost\b|\[::1\])")),
    ("localStorage usage", re.compile(r"\blocalStorage\b")),
    ("sessionStorage usage", re.compile(r"\bsessionStorage\b")),
    (
        "jizaihou test_web_ui.py strict regex",
        re.compile(r"(?i)<style\b|\bstyle\s*=|data:[\w/+.-]*[,;]|https?://|(?<!:)//[a-z]+\."),
    ),
)


class ManifestAndLayoutTests(unittest.TestCase):
    """校验 jizai-ui-plugin.json 与目录静态文件边界。"""

    def test_manifest_strict_contract(self) -> None:
        self.assertTrue(MANIFEST_PATH.is_file(), f"Missing manifest: {MANIFEST_PATH}")
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)
        self.assertEqual(
            data,
            {
                "id": "rpg_studio",
                "kind": "panel",
                "title": "RPG Studio",
                "entry": "rpg.js",
                "order": 36,
            },
        )
        self.assertRegex(data["id"], SLUG_RE)
        self.assertEqual(type(data["order"]), int)

        entry_path = (UI_PLUGIN_DIR / data["entry"]).resolve()
        self.assertTrue(entry_path.is_relative_to(UI_PLUGIN_DIR.resolve()))
        self.assertTrue(entry_path.is_file())
        self.assertEqual(entry_path.suffix, ".js")

    def test_plugin_dir_contains_only_allowed_static_assets(self) -> None:
        files = [p for p in UI_PLUGIN_DIR.rglob("*") if p.is_file()]
        self.assertTrue(files, "ui_plugin directory must not be empty")
        for path in files:
            self.assertFalse(path.is_symlink(), f"Symlink not allowed: {path}")
            self.assertIn(
                path.suffix.lower(),
                ALLOWED_EXTS,
                f"Disallowed file extension in ui_plugin/: {path.name}",
            )
            self.assertNotIn("_versions", path.parts)


class StaticCspAndApiAlignmentTests(unittest.TestCase):
    """静态 CSP 全量红线扫描 + CSS 响应性 + T04 API 契约对齐检查。"""

    def test_zero_csp_violations_across_all_ui_assets(self) -> None:
        assets = sorted(p for p in UI_PLUGIN_DIR.rglob("*") if p.is_file())
        self.assertGreaterEqual(len(assets), 3)
        for asset in assets:
            content = asset.read_text(encoding="utf-8")
            for label, pattern in FORBIDDEN_CSP_PATTERNS:
                match = pattern.search(content)
                self.assertIsNone(
                    match,
                    f"CSP violation [{label}] in {asset.name}: {match.group(0) if match else ''!r}",
                )

    def test_js_contract_and_t04_api_alignment(self) -> None:
        js_files = sorted(UI_PLUGIN_DIR.glob("*.js"))
        self.assertGreaterEqual(len(js_files), 4)
        js_text = JS_PATH.read_text(encoding="utf-8")
        combined_js = "\n".join(p.read_text(encoding="utf-8") for p in js_files)

        # 入口 rpg.js 导出 activate(ctx) 并注册 rpg_studio 面板 + 幂等样式加载 + disposed/cleanup
        self.assertRegex(js_text, r"export\s+function\s+activate\s*\(\s*ctx\s*\)")
        self.assertIn("ctx.registerPanel(", js_text)
        self.assertIn("'rpg_studio'", js_text)
        self.assertIn("/ext/rpg_studio/rpg.css", js_text)
        self.assertIn("document.getElementById(", js_text)
        self.assertIn("X-Jizai-Arm", js_text)
        self.assertIn("dry_run", js_text)
        self.assertIn("disposed", js_text)
        self.assertIn("controller.abort()", js_text)
        self.assertIn("ctx.kit.emptyState", combined_js)

        # 确认全部 14 条 T04 契约端点都在 rpg.js 中精准对齐
        for endpoint in REQUIRED_RPG_API_PATHS:
            self.assertIn(f"'{endpoint}'", js_text, f"Missing T04 API endpoint in rpg.js: {endpoint}")

        # 检查全部前端 JS 中的 /api/rpg/* 路径字面量无拼写漂移
        found_rpg_paths = set(re.findall(r"/api/rpg/[A-Za-z0-9_/-]+", combined_js))
        allowed_paths = set(REQUIRED_RPG_API_PATHS) | OPTIONAL_CAPABILITY_API_PATHS
        self.assertEqual(
            found_rpg_paths - allowed_paths,
            set(),
            f"Unexpected /api/rpg/* paths found: {sorted(found_rpg_paths - allowed_paths)}",
        )

    def test_css_uses_workbench_tokens_and_inner_table_scroll(self) -> None:
        css_text = CSS_PATH.read_text(encoding="utf-8")
        for token in (
            "var(--surface)",
            "var(--elevated)",
            "var(--text)",
            "var(--muted)",
            "var(--grid)",
            "var(--accent)",
            "var(--danger)",
            "var(--radius)",
            "var(--font-mono)",
        ):
            self.assertIn(token, css_text, f"rpg.css should reuse workbench token {token}")

        self.assertIn(".jz-rpg-scroll", css_text)
        self.assertIn("overflow-x: auto", css_text)
        self.assertIn("max-width: 100%", css_text)
        self.assertIn("[hidden]", css_text)
        self.assertIn("display: none", css_text)

        # P1-2: 阻断宿主 shell.css .jz-card button + button 8px 边距穿透
        self.assertRegex(
            css_text,
            r"\.jz-rpg\s+\.jz-card\s+button\s*\+\s*button\s*\{[^}]*margin-inline-start\s*:\s*0\s*;",
        )
        # P2: 去掉 td:last-child 全局 nowrap 误伤，改用显式 .jz-rpg-col-actions
        self.assertNotIn(".jz-rpg-table td:last-child", css_text)
        self.assertIn(".jz-rpg-table td.jz-rpg-col-actions", css_text)
        # P2: 移除 .jz-rpg-lib-card 伪 cursor: pointer
        lib_card_match = re.search(r"\.jz-rpg-lib-card\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(lib_card_match)
        self.assertNotIn("cursor: pointer", lib_card_match.group(1))


class NodeSyntaxAndVirtualDomSmokeTests(unittest.TestCase):
    """使用本机 Node.js 验证 ES 模块语法与虚拟 DOM 挂载 / 读写 / 异步代际 / 清理闭环。"""

    def setUp(self) -> None:
        self.node_bin = shutil.which("node")
        if not self.node_bin:
            self.skipTest("node executable not available on PATH")

    def test_es_module_syntax_check(self) -> None:
        for js_file in sorted(UI_PLUGIN_DIR.glob("*.js")):
            proc = subprocess.run(
                [self.node_bin, "--check", str(js_file)],
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"node --check failed for {js_file.name}:\n{proc.stderr}")

    def test_virtual_dom_mount_readonly_late_response_and_full_flow(self) -> None:
        script = r"""
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';

const jsUrl = pathToFileURL(process.argv[2]).href;

class MockClassList {
  constructor(owner) {
    this._owner = owner;
    this._set = new Set();
  }
  add(...names) {
    for (const n of names) if (n) this._set.add(n);
    this._sync();
  }
  remove(...names) {
    for (const n of names) this._set.delete(n);
    this._sync();
  }
  contains(n) { return this._set.has(n); }
  _sync() { this._owner._className = [...this._set].join(' '); }
}

class MockElement {
  constructor(tag) {
    this.tagName = tag.toLowerCase();
    this.children = [];
    this.attributes = new Map();
    this._text = '';
    this._className = '';
    this.classList = new MockClassList(this);
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this.id = '';
    this.rel = '';
    this.href = '';
    this.type = '';
    this.placeholder = '';
    this.onclick = null;
    this.onchange = null;
  }
  get className() { return this._className; }
  set className(val) {
    this._className = String(val || '');
    this.classList._set = new Set(this._className.split(/\s+/).filter(Boolean));
  }
  get textContent() {
    return this._text + this.children.map(c => c.textContent).join('');
  }
  set textContent(v) {
    this._text = String(v ?? '');
    this.children = [];
  }
  // 严格陷阱：运行期严禁访问 .style 或 HTML 注入属性
  get style() { throw new Error('CSP VIOLATION: .style accessed'); }
  set style(_) { throw new Error('CSP VIOLATION: .style mutated'); }
  set innerHTML(_) { throw new Error('CSP VIOLATION: innerHTML mutated'); }
  set outerHTML(_) { throw new Error('CSP VIOLATION: outerHTML mutated'); }
  insertAdjacentHTML() { throw new Error('CSP VIOLATION: insertAdjacentHTML called'); }

  append(...nodes) {
    for (const n of nodes) if (n !== undefined && n !== null) this.children.push(n);
  }
  prepend(...nodes) {
    this.children.unshift(...nodes.filter(n => n !== undefined && n !== null));
  }
  replaceChildren(...nodes) {
    this._text = '';
    this.children = [];
    this.append(...nodes);
  }
  setAttribute(k, v) {
    assert.notEqual(String(k).toLowerCase(), 'style', 'CSP VIOLATION: setAttribute(style)');
    this.attributes.set(k, String(v));
  }
  getAttribute(k) {
    return this.attributes.get(k) ?? null;
  }
  click() {
    if (typeof this.onclick === 'function' && !this.disabled) {
      return this.onclick({ currentTarget: this, target: this });
    }
  }
}

const head = new MockElement('head');
globalThis.document = {
  head,
  createElement: tag => new MockElement(tag),
  getElementById: id => head.children.find(c => c.id === id) || null,
};

const activeTimers = new Set();
globalThis.setInterval = fn => { const h = { fn }; activeTimers.add(h); return h; };
globalThis.clearInterval = h => { activeTimers.delete(h); };

const kit = {
  emptyState(title, detail = '') {
    const box = document.createElement('div');
    box.className = 'jz-empty';
    box.setAttribute('role', 'status');
    const h3 = document.createElement('h3');
    h3.textContent = title;
    const p = document.createElement('p');
    p.textContent = detail;
    box.append(h3, p);
    return box;
  },
};

const allNodes = root => [root, ...root.children.flatMap(allNodes)];
const findButton = (root, text) => allNodes(root).find(n => n.tagName === 'button' && n.textContent === text);
const findButtonIncludes = (root, substr) => allNodes(root).find(n => n.tagName === 'button' && n.textContent.includes(substr));
const flush = async () => { for (let i = 0; i < 16; i++) await new Promise(r => setImmediate(r)); };

const mod = await import(jsUrl);
assert.equal(typeof mod.activate, 'function');
assert.equal(Object.keys(mod.RPG_API).length, 14);

// 场景 1：只读模式 + 晚到响应（disposed 防护）+ 幂等 CSS 注入 + cleanup 完整回收
{
  let registeredId = null;
  let panelSpec = null;
  const pending = [];
  const signals = [];
  let targetOffCalls = 0;

  const ctx = {
    kit,
    manifest: { auth_role: 'read_only', read_only: true, api_routes: [] },
    registerPanel(id, spec) { registeredId = id; panelSpec = spec; },
    target: { get: () => '', onChange: () => () => { targetOffCalls++; } },
    api(path, options = {}) {
      signals.push(options.signal);
      assert.equal(options.method || 'GET', 'GET');
      return new Promise(resolve => pending.push(() => resolve({
        version: '0.1.0',
        vxace: { loaded: false },
        mvmz: { connected: false },
      })));
    },
  };

  mod.activate(ctx);
  assert.equal(registeredId, 'rpg_studio');
  assert.equal(panelSpec.title, 'RPG Studio');
  assert.equal(panelSpec.order, 36);
  assert.equal(typeof panelSpec.iconPath, 'string');
  assert.match(panelSpec.iconPath, /^[MmLlHhVvCcSsQqTtAaZz0-9.,+\-\s]{16,1024}$/);
  assert.notEqual(panelSpec.icon, 'R');

  // 1A: 晚到响应在 cleanup 后不得重建 DOM
  const hostLate = new MockElement('div');
  const cleanupLate = panelSpec.mount(ctx, hostLate);
  assert.equal(head.children.filter(c => c.id === 'jz-rpg-studio-css').length, 1);
  cleanupLate();
  pending.splice(0).forEach(fn => fn());
  await flush();
  assert.equal(hostLate.children.length, 0);
  assert.equal(activeTimers.size, 0);
  assert.equal(targetOffCalls, 1);
  assert.ok(signals.every(s => s && s.aborted));

  // 1B: 只读模式正常加载应呈现 emptyState 且无任何可点击修改按钮
  const hostRo = new MockElement('div');
  const cleanupRo = panelSpec.mount(ctx, hostRo);
  assert.equal(head.children.filter(c => c.id === 'jz-rpg-studio-css').length, 1, 'CSS link must be idempotent');
  pending.splice(0).forEach(fn => fn());
  await flush();
  const nodesRo = allNodes(hostRo);
  assert.ok(nodesRo.some(n => n.className === 'jz-empty'));
  assert.ok(!nodesRo.some(n => n.tagName === 'button' && !n.disabled && /解锁修改|一键洗中文名|一键静音|设置金币/.test(n.textContent)));
  cleanupRo();
  cleanupRo(); // 幂等二次清理不报错
  assert.equal(hostRo.children.length, 0);
  assert.equal(activeTimers.size, 0);
}

// 场景 2：管理员模式完整交互（自动识别、锁门控、15分钟解锁、干跑、实写+一键撤销、洗名、静音、Diff、扫描连 MV/MZ、JCT 导出）
{
  const calls = [];
  let panelSpec = null;
  const ctx = {
    kit,
    manifest: {
      auth_role: 'admin',
      read_only: false,
      api_routes: [
        { method: 'GET', path: '/api/rpg/status' },
        { method: 'POST', path: '/api/rpg/arm' },
        { method: 'POST', path: '/api/rpg/disarm' },
        { method: 'GET', path: '/api/rpg/library' },
        { method: 'POST', path: '/api/rpg/detect' },
        { method: 'GET', path: '/api/rpg/vxace/backups' },
        { method: 'POST', path: '/api/rpg/vxace/restore' },
        { method: 'GET', path: '/api/rpg/mvmz/scan' },
        { method: 'POST', path: '/api/rpg/mvmz/launch' },
      ],
    },
    registerPanel(_, spec) { panelSpec = spec; },
    target: { get: () => '', onChange: () => () => {} },
    async api(path, options = {}) {
      const url = new URL(path, 'http://127.0.0.1');
      const body = options.body ? JSON.parse(options.body) : null;
      const headers = options.headers || {};
      calls.push({ method: options.method || 'GET', pathname: url.pathname, search: url.search, headers, body });

      if (url.pathname === '/api/rpg/status') {
        return { version: '0.1.0', vxace: { loaded: false }, mvmz: { connected: false } };
      }
      if (url.pathname === '/api/rpg/library') {
        return { items: [{ game_dir: 'C:\\FakeGame', engine: 'vxace', title: '测试勇者', last_opened: '2026-12-19T19:00:00' }] };
      }
      if (url.pathname === '/api/rpg/detect') {
        if (body.game_dir === 'C:\\EncryptedVx') {
          return { game_dir: 'C:\\EncryptedVx', engine: 'unknown', has_rgss3a: true, save_count: 0 };
        }
        return { game_dir: body.game_dir, engine: 'vxace', has_rgss3a: false, game_title: '测试勇者', save_count: 2 };
      }
      if (url.pathname === '/api/rpg/arm') {
        assert.equal(body.ttl_sec, 900);
        return { arm_token: 'arm-test-token', expires_in: 900 };
      }
      if (url.pathname === '/api/rpg/disarm') {
        return { armed: false, disarmed: true };
      }
      if (url.pathname === '/api/rpg/vxace/open') {
        return {
          game_dir: body.game_dir,
          game_title: '测试勇者',
          saves: [{ name: 'Save01.rvdata2', size: 8192, playtime_s: '00:12:34' }, { name: 'Save02.rvdata2', size: 9000 }],
        };
      }
      if (url.pathname === '/api/rpg/vxace/save') {
        return {
          save_name: 'Save01.rvdata2',
          gold: 500,
          steps: 42,
          map_id: 2,
          map_name: '王都广场',
          player: { x: 5, y: 8, move_speed: 4, through: false },
          system: { encounter_disabled: false, save_disabled: true, menu_disabled: true, formation_disabled: false },
          actors: [{ actor_id: 1, name: 'ルカ', nickname: '勇者', level: 10, hp: 100, mp: 50, in_party: true }],
          inventory: { items: [{ id: 1, name: '回复药', count: 3 }], weapons: [], armors: [], formats: { items: 'hash', weapons: 'hash', armors: 'hash' } },
          switches: { storage: 'array', total: 10, on_count: 1 },
          variables: { storage: 'array', total: 10, non_zero_count: 1 },
        };
      }
      if (url.pathname === '/api/rpg/vxace/backups') {
        return { items: [{ backup_rel_path: 'Save/_versions/20261219_mutate/Save01.rvdata2', scope: 'save', target_name: 'Save01.rvdata2', tag: '20261219_mutate', size: 8192, mtime: '2026-12-19T19:01:00' }] };
      }
      if (url.pathname === '/api/rpg/vxace/restore') {
        assert.equal(headers['X-Jizai-Arm'], 'arm-test-token');
        return { restored: !body.dry_run, dry_run: Boolean(body.dry_run), scope: 'save', target_name: 'Save01.rvdata2', backup_rel_path: body.backup_rel_path, pre_restore_rel_path: 'Save/_versions/20261219_pre_restore/Save01.rvdata2' };
      }
      if (url.pathname === '/api/rpg/vxace/database') {
        const kind = url.searchParams.get('kind');
        if (kind === 'sounds') return { items: [{ index: 0, label: 'Cursor', name: 'Cursor1', volume: 80, pitch: 100, muted: false }] };
        if (kind === 'maps') return { items: [{ id: 1, name: '世界', parent_id: 0, order: 1 }, { id: 2, name: '王都', parent_id: 1, order: 2 }] };
        return { items: [{ id: 1, name: '回复药', price: 50, description: '恢复 HP' }] };
      }
      if (url.pathname === '/api/rpg/vxace/switches') {
        return { offset: 0, total_matched: 1, items: [{ id: 1, name: '主线开始', value: true }] };
      }
      if (url.pathname === '/api/rpg/vxace/variables') {
        return { offset: 0, total_matched: 1, items: [{ id: 1, name: '好感度', value: 25 }] };
      }
      if (url.pathname === '/api/rpg/vxace/diff') {
        return {
          has_changes: true,
          gold: { before: 500, after: 800, delta: 300, changed: true },
          steps: { before: 42, after: 60, delta: 18, changed: true },
          map: { before: { map_id: 2 }, after: { map_id: 3 }, changed: true },
          switches: [{ id: 1, name: '主线开始', before: false, after: true }],
          variables: [{ id: 1, name: '好感度', before: 10, after: 25, delta: 15 }],
          inventory: { items: [{ id: 1, name: '回复药', before: 1, after: 3, delta: 2 }], weapons: [], armors: [] },
          actors: [],
        };
      }
      if (url.pathname === '/api/rpg/vxace/mutate' || url.pathname === '/api/rpg/vxace/wash_names' || url.pathname === '/api/rpg/vxace/sounds') {
        assert.equal(headers['X-Jizai-Arm'], 'arm-test-token');
        return {
          dry_run: body.dry_run,
          applied: !body.dry_run,
          changed: true,
          patch_count: 1,
          backup_rel_path: body.dry_run ? null : 'Save/_versions/20261219_mutate/Save01.rvdata2',
          changes: [{ field: 'gold', before: 500, after: 100500 }],
          conflicts: [],
        };
      }
      if (url.pathname === '/api/rpg/mvmz/scan') {
        return { ports_scanned: [9222], targets: [{ port: 9222, title: 'MZ测试', url: 'chrome-extension://abc/index.html', ws_url: 'ws://127.0.0.1:9222/devtools/page/1', type: 'page', priority: 0 }] };
      }
      if (url.pathname === '/api/rpg/mvmz/connect') {
        return { engine: 'MZ', rpgmaker_version: '1.8.0', game_title: 'MZ测试', ws_url: body.ws_url || 'ws://127.0.0.1:9222/devtools/page/1' };
      }
      if (url.pathname === '/api/rpg/mvmz/inspect') {
        const sec = url.searchParams.get('section');
        if (sec === 'overview') return { engine: 'MZ', engine_version: '1.8.0', title: 'MZ测试', gold: 1200, map_id: 1, map_name: '序章', player: { x: 2, y: 3, move_speed: 4, through: false }, system: { encounter_disabled: false, save_enabled: true, menu_enabled: true } };
        return { items: [] };
      }
      if (url.pathname === '/api/rpg/mvmz/mutate') {
        assert.equal(headers['X-Jizai-Arm'], 'arm-test-token');
        return { ok: true, dry_run: body.dry_run, count: 1, planned: [{ op: 'recover_all' }], applied: body.dry_run ? [] : [{ op: 'recover_all', result: { ok: true } }] };
      }
      if (url.pathname === '/api/rpg/mvmz/jct') {
        return { format_version: '1.0', meta: { app_name: 'rpgmaker_mvmz' }, table: { addresses: [{}], commands: [{}] }, checksum: 'abcdef1234567890' };
      }
      throw new Error('Unhandled route: ' + url.pathname);
    },
  };

  mod.activate(ctx);
  const host = new MockElement('div');
  const cleanup = panelSpec.mount(ctx, host);
  await flush();

  // 加密包目录（仅 Game.rgss3a、无明文 Data/）应展示明确中文边界提示，且清洗首尾引号
  const dirInput = allNodes(host).find(n => n.tagName === 'input' && n.placeholder.includes('游戏文件夹'));
  assert.ok(dirInput, 'Expected unified game directory input');
  dirInput.value = '  "C:\\EncryptedVx"  ';
  findButton(host, '自动识别并打开').click();
  await flush();
  const encDetectCall = calls.find(c => c.pathname === '/api/rpg/detect');
  assert.equal(encDetectCall?.body?.game_dir, 'C:\\EncryptedVx', 'Frontend must strip outer quotes before detect');
  assert.equal(dirInput.value, 'C:\\EncryptedVx', 'Input value should reflect sanitized path');
  const rgssAlert = allNodes(host).find(n => n.className === 'jz-rpg-alert');
  assert.ok(
    rgssAlert && rgssAlert.textContent.includes('Game.rgss3a') && rgssAlert.textContent.includes('Data/'),
    'Expected clear Chinese rgss3a boundary hint in alert box',
  );
  assert.equal(calls.filter(c => c.pathname === '/api/rpg/vxace/open').length, 0);

  // 自动识别并打开带单引号的 VX Ace 目录（同样自动去引号）
  dirInput.value = "'C:\\FakeGame'";
  findButton(host, '自动识别并打开').click();
  await flush();
  const openCall = calls.find(c => c.pathname === '/api/rpg/vxace/open');
  assert.equal(openCall?.body?.game_dir, 'C:\\FakeGame', 'openVxDir must pass quote-stripped directory');

  // 未解锁保护时点「+10万」必须被前端拦截（0 写请求），并提示解锁修改
  const beforeMutate = calls.filter(c => c.pathname === '/api/rpg/vxace/mutate').length;
  findButton(host, '+10万').click();
  await flush();
  assert.equal(calls.filter(c => c.pathname === '/api/rpg/vxace/mutate').length, beforeMutate);
  const alertNode = allNodes(host).find(n => n.className === 'jz-rpg-alert');
  assert.ok(alertNode && alertNode.textContent.includes('解锁修改'), 'Locked write should prompt unlocking');

  // 点击顶栏安全锁解锁修改（900s）
  findButtonIncludes(host, '点击解锁修改').click();
  await flush();

  // 勾选开发者抽屉中的「仅干跑预演模式」并点「+10万」-> 触发 dry_run: true
  const dryLabel = allNodes(host).find(n => n.tagName === 'label' && n.textContent.includes('仅干跑预演模式'));
  const dryChk = dryLabel && dryLabel.children.find(n => n.tagName === 'input' && n.type === 'checkbox');
  assert.ok(dryChk, 'Expected dry_run checkbox in dev drawer');
  dryChk.checked = true;
  dryChk.onchange();
  findButton(host, '+10万').click();
  await flush();
  assert.equal(calls.filter(c => c.pathname === '/api/rpg/vxace/mutate' && c.body.dry_run === true).length, 1);

  // 关闭干跑模式 -> 真实写入 + 撤销 Toast + 洗中文名 + 静音 + Diff
  dryChk.checked = false;
  dryChk.onchange();
  findButton(host, '+10万').click();
  await flush();
  assert.equal(calls.filter(c => c.pathname === '/api/rpg/vxace/mutate' && c.body.dry_run === false).length, 1);

  const undoBtn = findButtonIncludes(host, '撤销');
  assert.ok(undoBtn && !undoBtn.hidden, 'Expected undo button in toast after VX Ace write');
  undoBtn.click();
  await flush();

  findButtonIncludes(host, '一键洗中文名').click();
  await flush();
  findButtonIncludes(host, '一键静音刺耳菜单音').click();
  await flush();

  findButton(host, '🗺️ 地图与对比').click();
  await flush();
  findButton(host, '一键对比差异').click();
  await flush();

  // 扫描运行中 MV/MZ -> 一键连接 -> 全队满恢复 -> 导出 JCT -> 切回只读锁
  findButton(host, '扫描运行中 MV/MZ').click();
  await flush();
  findButton(host, '一键连接').click();
  await flush();
  findButton(host, '⚡ 快捷修改').click();
  await flush();
  findButtonIncludes(host, '全队一键满血满蓝恢复').click();
  await flush();

  findButton(host, '⚙️ 高级与开关').click();
  await flush();
  findButtonIncludes(host, '便携预设').click();
  await flush();
  findButtonIncludes(host, '生成 .jct.json').click();
  await flush();

  findButtonIncludes(host, '允许修改').click();
  await flush();

  // 核对全部核心与增强路由均被真实调用
  const pathsCalled = new Set(calls.map(c => c.pathname));
  for (const p of [
    '/api/rpg/status', '/api/rpg/library', '/api/rpg/detect', '/api/rpg/arm', '/api/rpg/disarm',
    '/api/rpg/vxace/open', '/api/rpg/vxace/save', '/api/rpg/vxace/mutate', '/api/rpg/vxace/restore',
    '/api/rpg/vxace/wash_names', '/api/rpg/vxace/sounds', '/api/rpg/vxace/diff',
    '/api/rpg/mvmz/scan', '/api/rpg/mvmz/connect', '/api/rpg/mvmz/inspect', '/api/rpg/mvmz/mutate', '/api/rpg/mvmz/jct',
  ]) {
    assert.ok(pathsCalled.has(p), `Expected API call to ${p}`);
  }

  cleanup();
  assert.equal(host.children.length, 0);
  assert.equal(activeTimers.size, 0);
}

console.log('VIRTUAL_DOM_SMOKE_OK');
"""
        proc = subprocess.run(
            [self.node_bin, "--input-type=module", "-", str(JS_PATH)],
            input=script,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Virtual DOM smoke failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("VIRTUAL_DOM_SMOKE_OK", proc.stdout)

    def test_redteam_round2_frontend_regressions(self) -> None:
        """覆盖二轮红队 T03 全部前端 P0/P1/P2 修复点的虚拟 DOM 回归测试。"""
        script = r"""
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';

const jsUrl = pathToFileURL(process.argv[2]).href;

class MockClassList {
  constructor(owner) {
    this._owner = owner;
    this._set = new Set();
  }
  add(...names) {
    for (const n of names) if (n) this._set.add(n);
    this._sync();
  }
  remove(...names) {
    for (const n of names) this._set.delete(n);
    this._sync();
  }
  contains(n) { return this._set.has(n); }
  _sync() { this._owner._className = [...this._set].join(' '); }
}

class MockElement {
  constructor(tag) {
    this.tagName = tag.toLowerCase();
    this.children = [];
    this.attributes = new Map();
    this._text = '';
    this._className = '';
    this.classList = new MockClassList(this);
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this.id = '';
    this.rel = '';
    this.href = '';
    this.download = '';
    this.type = '';
    this.placeholder = '';
    this.title = '';
    this.onclick = null;
    this.onchange = null;
    this.oninput = null;
    this.onkeydown = null;
    this._clicked = 0;
  }
  get className() { return this._className; }
  set className(val) {
    this._className = String(val || '');
    this.classList._set = new Set(this._className.split(/\s+/).filter(Boolean));
  }
  get textContent() {
    return this._text + this.children.map(c => c.textContent).join('');
  }
  set textContent(v) {
    this._text = String(v ?? '');
    this.children = [];
  }
  get style() { throw new Error('CSP VIOLATION: .style accessed'); }
  set style(_) { throw new Error('CSP VIOLATION: .style mutated'); }
  set innerHTML(_) { throw new Error('CSP VIOLATION: innerHTML mutated'); }
  set outerHTML(_) { throw new Error('CSP VIOLATION: outerHTML mutated'); }
  insertAdjacentHTML() { throw new Error('CSP VIOLATION: insertAdjacentHTML called'); }

  append(...nodes) {
    for (const n of nodes) if (n !== undefined && n !== null) this.children.push(n);
  }
  prepend(...nodes) {
    this.children.unshift(...nodes.filter(n => n !== undefined && n !== null));
  }
  replaceChildren(...nodes) {
    this._text = '';
    this.children = [];
    this.append(...nodes);
  }
  setAttribute(k, v) {
    assert.notEqual(String(k).toLowerCase(), 'style', 'CSP VIOLATION: setAttribute(style)');
    this.attributes.set(k, String(v));
  }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  click() {
    this._clicked += 1;
    if (typeof this.onclick === 'function' && !this.disabled) {
      return this.onclick({ currentTarget: this, target: this });
    }
  }
  triggerKey(key, extra = {}) {
    if (typeof this.onkeydown === 'function') {
      let prevented = false;
      this.onkeydown({ key, preventDefault: () => { prevented = true; }, ...extra });
      return prevented;
    }
    return false;
  }
}

const head = new MockElement('head');
globalThis.document = {
  head,
  createElement: tag => new MockElement(tag),
  getElementById: id => head.children.find(c => c.id === id) || null,
};

const activeIntervals = new Set();
const activeTimeouts = new Map();
let nextTimeoutId = 1;
globalThis.setInterval = fn => { const h = { fn }; activeIntervals.add(h); return h; };
globalThis.clearInterval = h => { activeIntervals.delete(h); };
globalThis.setTimeout = (fn, ms) => {
  const id = nextTimeoutId++;
  activeTimeouts.set(id, { fn, ms });
  return id;
};
globalThis.clearTimeout = id => { activeTimeouts.delete(id); };

const createdBlobUrls = [];
const revokedBlobUrls = [];
const origCreateObjectURL = URL.createObjectURL;
const origRevokeObjectURL = URL.revokeObjectURL;
URL.createObjectURL = () => {
  const u = `blob:mock-${createdBlobUrls.length + 1}`;
  createdBlobUrls.push(u);
  return u;
};
URL.revokeObjectURL = u => { revokedBlobUrls.push(u); };

const runNextTimeout = async () => {
  const first = activeTimeouts.entries().next();
  if (first.done) return false;
  const [id, rec] = first.value;
  activeTimeouts.delete(id);
  rec.fn();
  await flush();
  return true;
};

const kit = {
  emptyState(title, detail = '') {
    const box = document.createElement('div');
    box.className = 'jz-empty';
    box.setAttribute('role', 'status');
    const h3 = document.createElement('h3');
    h3.textContent = title;
    const p = document.createElement('p');
    p.textContent = detail;
    box.append(h3, p);
    return box;
  },
};

const allNodes = root => [root, ...root.children.flatMap(allNodes)];
const findButton = (root, text) => allNodes(root).find(n => n.tagName === 'button' && n.textContent === text);
const findButtonIncludes = (root, substr) => allNodes(root).find(n => n.tagName === 'button' && n.textContent.includes(substr));
const flush = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); };

const mod = await import(jsUrl);

const fullRoutes = [
  { method: 'GET', path: '/api/rpg/status' },
  { method: 'POST', path: '/api/rpg/arm' },
  { method: 'POST', path: '/api/rpg/disarm' },
  { method: 'GET', path: '/api/rpg/library' },
  { method: 'POST', path: '/api/rpg/detect' },
  { method: 'GET', path: '/api/rpg/vxace/backups' },
  { method: 'POST', path: '/api/rpg/vxace/restore' },
  { method: 'GET', path: '/api/rpg/mvmz/scan' },
  { method: 'POST', path: '/api/rpg/mvmz/launch' },
];

const makeApiError = (code, status = 400) => {
  const err = new Error(code);
  err.code = code;
  err.status = status;
  return err;
};

// =========================================================================
// 回归组 1：P0-1 轮询解耦 + 标题画面 mvmz_inspect_failed 优雅等待 + P1-4 launch_warnings/错误码翻译
// =========================================================================
{
  const calls = [];
  let pauseLibrary = false, finishLibrary;
  let connectAttempt = 0;
  let overviewAttempt = 0;
  let panelSpec = null;

  const ctx = {
    kit,
    manifest: { auth_role: 'admin', read_only: false, api_routes: fullRoutes },
    registerPanel(_, spec) { panelSpec = spec; },
    target: { get: () => '', onChange: () => () => {} },
    async api(path, options = {}) {
      const url = new URL(path, 'http://127.0.0.1');
      const body = options.body ? JSON.parse(options.body) : null;
      calls.push({ method: options.method || 'GET', pathname: url.pathname, search: url.search, body });

      if (url.pathname === '/api/rpg/status') {
        return { version: '0.1.0', vxace: { loaded: false }, mvmz: { connected: false } };
      }
      if (url.pathname === '/api/rpg/library' && pauseLibrary) {
        return new Promise(resolve => { finishLibrary = () => resolve({ items: [] }); });
      }
      if (url.pathname === '/api/rpg/library') return { items: [] };
      if (url.pathname === '/api/rpg/arm') return { arm_token: 'arm-tok', expires_in: 900 };
      if (url.pathname === '/api/rpg/detect') {
        if (body.game_dir === 'C:\\MissingDir') throw makeApiError('game_dir_not_found', 404);
        if (body.game_dir === '\\\\server\\share') throw makeApiError('invalid_game_dir', 400);
        return {
          game_dir: 'C:\\MzGame',
          engine: 'mz',
          game_title: '星海旅人',
          exe_name: 'Game.exe',
          exe_candidates: ['Game.exe'],
          launch_warnings: ['disable_devtools_flag', 'steam_drm_detected'],
        };
      }
      if (url.pathname === '/api/rpg/mvmz/scan') return { ports_scanned: [9222], targets: [] };
      if (url.pathname === '/api/rpg/mvmz/launch') {
        return { launched: true, dry_run: false, port: 19222, exe_name: 'Game.exe', game_dir: 'C:\\MzGame' };
      }
      if (url.pathname === '/api/rpg/mvmz/connect') {
        connectAttempt += 1;
        if (connectAttempt === 1) throw makeApiError('cdp_target_not_found', 404);
        return { engine: 'MZ', rpgmaker_version: '1.8.0', game_title: '星海旅人', ws_url: 'ws://127.0.0.1:19222/devtools/page/1' };
      }
      if (url.pathname === '/api/rpg/mvmz/inspect') {
        const sec = url.searchParams.get('section');
        if (sec === 'overview') {
          overviewAttempt += 1;
          if (overviewAttempt <= 2) throw makeApiError('mvmz_inspect_failed', 400);
          return { engine: 'MZ', engine_version: '1.8.0', title: '星海旅人', gold: 900, map_id: 3, map_name: '港湾', player: { x: 4, y: 5, move_speed: 4, through: false }, system: { encounter_disabled: false, save_enabled: true, menu_enabled: true } };
        }
        if (sec === 'inventory') return { items: [{ id: 1, name: '药水', count: 5 }] };
        if (sec === 'actors') {
          return { actors: [{ actor_id: 1, name: '艾莉', nickname: '旅人', level: 15, hp: 120, mhp: 500, mp: 30, mmp: 100, in_party: true }] };
        }
        return { items: [] };
      }
      if (url.pathname === '/api/rpg/mvmz/mutate') {
        if (body.operations.inventory) return { ok: true, dry_run: false, count: 1,
          applied: [{ op: 'set_item', result: { name: '药水', clamped: true, requested: 99, after: 30 } }] };
        return { ok: true, dry_run: false, count: 1, applied: [{ op: 'actor_stats', result: { ok: true } }] };
      }
      throw new Error('Unhandled: ' + url.pathname);
    },
  };

  mod.activate(ctx);
  const host = new MockElement('div');
  const cleanup = panelSpec.mount(ctx, host);
  await flush();

  const alertBox = allNodes(host).find(n => n.className === 'jz-rpg-alert');
  const toastMsg = allNodes(host).find(n => n.className === 'jz-rpg-toast-msg');
  const dirInput = allNodes(host).find(n => n.tagName === 'input' && n.placeholder.includes('游戏文件夹'));

  // P1-4: 后端错误码中文翻译（game_dir_not_found & invalid_game_dir）+ P2 Enter 提交（含 isComposing 防误触）
  dirInput.value = 'C:\\MissingDir';
  dirInput.triggerKey('Enter', { isComposing: true });
  await flush();
  assert.equal(calls.filter(c => c.pathname === '/api/rpg/detect').length, 0, 'IME composing Enter must not submit');
  dirInput.triggerKey('Enter');
  await flush();
  assert.ok(alertBox.textContent.includes('找不到该游戏目录'), `Expected Chinese translation, got: ${alertBox.textContent}`);
  assert.ok(!alertBox.textContent.includes('game_dir_not_found'));

  dirInput.value = '\\\\server\\share';
  dirInput.triggerKey('Enter');
  await flush();
  assert.ok(alertBox.textContent.includes('UNC'), `Expected UNC Chinese translation, got: ${alertBox.textContent}`);

  // P1-4: 检测 MV/MZ 展示 launch_warnings 友好提醒
  dirInput.value = 'C:\\MzGame';
  dirInput.triggerKey('Enter');
  await flush();
  const warnNodes = allNodes(host).filter(n => n.className === 'jz-rpg-detect-warn');
  assert.equal(warnNodes.length, 2, 'Expected 2 launch_warnings banners');
  assert.ok(warnNodes[0].textContent.includes('--disable-devtools'));
  assert.ok(warnNodes[1].textContent.includes('Steam'));

  // P0-1: 一键启动 12 次自动连接轮询不自杀，且标题画面 mvmz_inspect_failed 优雅提示并续等
  findButtonIncludes(host, '点击解锁修改').click();
  await flush();
  findButton(host, '带调试端口启动并自动连接').click();
  await flush();
  assert.equal(activeTimeouts.size, 1, 'Launch poll timer should be scheduled');

  // 第 1 轮：connect 抛 cdp_target_not_found -> 不自杀，继续排第 2 轮！
  await runNextTimeout();
  assert.equal(connectAttempt, 1);
  assert.equal(activeTimeouts.size, 1, 'Poll MUST survive attempt 1 failure (launchPollGen decoupled from mvSessionGen)');

  // 第 2 轮：connect 成功，但游戏还在标题画面 -> inspect?section=overview 抛 mvmz_inspect_failed
  await runNextTimeout();
  assert.equal(connectAttempt, 2);
  assert.equal(overviewAttempt, 1);
  assert.equal(alertBox.textContent, '', 'Title screen mvmz_inspect_failed must not show red error');
  assert.ok(toastMsg.textContent.includes('已连上游戏窗口'), `Expected graceful title-screen notice, got: ${toastMsg.textContent}`);
  assert.equal(activeTimeouts.size, 1, 'Poll should continue waiting for in-game overview');

  // 第 3 轮：仍在标题画面 -> 只轮询 refreshMvOverview，不重复 POST /api/rpg/mvmz/connect
  await runNextTimeout();
  assert.equal(connectAttempt, 2, 'Must not reconnect CDP once already connected');
  assert.equal(overviewAttempt, 2);
  assert.equal(activeTimeouts.size, 1);

  // 第 4 轮：进入局内 -> overview 成功 -> 轮询自动收口
  await runNextTimeout();
  assert.equal(connectAttempt, 2);
  assert.equal(overviewAttempt, 3);
  assert.equal(activeTimeouts.size, 0, 'Poll should stop cleanly once overview ready');
  assert.ok(toastMsg.textContent.includes('已连接实时游戏'));

  // P1-6: MV/MZ 角色队伍只改 HP 不传 level（绝不清 EXP），未修改不发写请求
  findButton(host, '👥 角色队伍').click();
  await flush();
  const hpInput = allNodes(host).find(n => n.tagName === 'input' && n.getAttribute('aria-label') === '角色 1 HP');
  assert.ok(hpInput, 'Expected actor 1 HP input');
  // 未修改直接点保存 -> 0 写请求 + 提示
  findButton(host, '保存').click();
  await flush();
  assert.equal(calls.filter(c => c.pathname === '/api/rpg/mvmz/mutate').length, 0);
  assert.ok(toastMsg.textContent.includes('未修改任何属性'));

  // 只改 HP -> 仅发送 { actor_id: 1, hp: 450 }，不含 level/mp
  hpInput.value = '450';
  findButton(host, '保存').click();
  await flush();
  const mvMutCalls = calls.filter(c => c.pathname === '/api/rpg/mvmz/mutate');
  assert.equal(mvMutCalls.length, 1);
  assert.deepEqual(mvMutCalls[0].body.operations.actors, [{ actor_id: 1, hp: 450 }]);

  findButton(host, '🎒 物品装备').click();
  await flush();
  findButton(host, '99').click();
  await flush();
  assert.ok(toastMsg.textContent.includes('实际数量 30'));

  // P0-1 额外验证：断开后再次一键启动并立即手动连接 -> !fromPoll 取消自动轮询定时器
  findButton(host, '刷新').click(); // status 返回 connected: false -> 复位 mvState
  await flush();
  dirInput.value = 'C:\\MzGame';
  dirInput.triggerKey('Enter');
  await flush();
  findButton(host, '带调试端口启动并自动连接').click();
  await flush();
  assert.equal(activeTimeouts.size, 1, 'Expected active launch poll timer before manual connect');
  const manualPortInput = allNodes(host).find(n => n.tagName === 'input' && n.placeholder === '9222');
  assert.ok(manualPortInput);
  manualPortInput.value = '19222';
  manualPortInput.triggerKey('Enter');
  await flush();
  assert.equal(activeTimeouts.size, 0, 'Manual connect (!fromPoll) MUST cancel active launch poll timer');

  dirInput.triggerKey('Enter');
  await flush();
  pauseLibrary = true;
  findButton(host, '带调试端口启动并自动连接').click();
  await flush();
  assert.equal(typeof finishLibrary, 'function');
  cleanup();
  finishLibrary();
  await flush();
  assert.equal(activeIntervals.size, 0);
  assert.equal(activeTimeouts.size, 0);
}

// =========================================================================
// 回归组 2：P0-2 防串库撤销 + P0-3 高级页第 2 页稳定/切档/撤销重载 + P1-1/P1-3/P1-5/P1-8 + P2 全集
// =========================================================================
{
  const calls = [];
  let panelSpec = null;
  let currentGame = 'C:\\GameA';
  let statusVxLoaded = false;
  let statusMvConnected = false;
  let soundsMuted = false;
  let sw105Val = false;
  let mismatch = false;
  let pauseNextLibrary = false, resumeLibrary, failRows = false, failOpen = false;
  let newBackup = '';
  let rejectSave, finishWrite;
  let holdSave = false, holdWrite = false;
  let mutateNoOp = false;
  let allSavesCorrupt = false;
  let pendingJctResolve = null;

  const ctx = {
    kit,
    manifest: { auth_role: 'admin', read_only: false, api_routes: fullRoutes },
    registerPanel(_, spec) { panelSpec = spec; },
    target: { get: () => '', onChange: () => () => {} },
    async api(path, options = {}) {
      const url = new URL(path, 'http://127.0.0.1');
      const body = options.body ? JSON.parse(options.body) : null;
      calls.push({ method: options.method || 'GET', pathname: url.pathname, search: url.search, body });

      if (url.pathname === '/api/rpg/status') {
        return {
          version: '0.1.0',
          vxace: statusVxLoaded
            ? { loaded: true, game_dir: currentGame, game_title: currentGame === 'C:\\GameA' ? '游戏A' : '游戏B', save_in_root: currentGame === 'C:\\GameB', saves: [{ name: 'Save01.rvdata2', size: 4096 }] }
            : { loaded: false, game_dir: null },
          mvmz: statusMvConnected
            ? { connected: true, engine: 'MZ', rpgmaker_version: '1.8.0', game_title: '实时MZ', ws_url: 'ws://127.0.0.1:9222/devtools/page/1' }
            : { connected: false, ws_url: null },
        };
      }
      if (url.pathname === '/api/rpg/library') {
        if (pauseNextLibrary) return new Promise(resolve => {
          resumeLibrary = () => { pauseNextLibrary = false; resolve({ items: [] }); };
        });
        return { items: [] };
      }
      if (url.pathname === '/api/rpg/arm') return { arm_token: 'arm-tok-2', expires_in: 900 };
      if (url.pathname === '/api/rpg/detect') {
        if (body.game_dir.includes('SecondMZ')) return {
          persisted: false,
          game_dir: body.game_dir, engine: 'mz', game_title: '第二款', exe_name: 'Game.exe', launch_warnings: ['Steam'],
        };
        return { game_dir: body.game_dir, engine: 'vxace', game_title: body.game_dir.includes('GameB') ? '游戏B' : '游戏A', save_count: 2 };
      }
      if (url.pathname === '/api/rpg/vxace/open') {
        if (failOpen) throw makeApiError('vxace_parse_error');
        if (body.game_dir.includes('GameB')) pauseNextLibrary = true;
        currentGame = body.game_dir;
        statusVxLoaded = true;
        if (currentGame === 'C:\\GameZero') {
          return { game_dir: currentGame, game_title: '空档游戏', save_in_root: true, saves: [] };
        }
        if (currentGame === 'C:\\GameNoBackup') {
          return { game_dir: currentGame, game_title: '无备份游戏', save_in_root: false, saves: [{ name: 'Save01.rvdata2', size: 1024 }] };
        }
        if (currentGame === 'C:\\GameCorrupt') {
          allSavesCorrupt = true;
          return { game_dir: currentGame, game_title: '全坏档', save_in_root: false, saves: [{ name: 'Save01.rvdata2', error: 'bad marshal' }] };
        }
        allSavesCorrupt = false;
        if (currentGame === 'C:\\GameB') {
          return {
            game_dir: currentGame,
            game_title: '游戏B',
            persisted: false,
            save_in_root: true,
            saves: [{ name: 'Save01.rvdata2', error: 'corrupt header' }, { name: 'Save02.rvdata2', size: 2048 }],
          };
        }
        return {
          game_dir: currentGame,
          game_title: '游戏A',
          save_in_root: false,
          saves: [{ name: 'Save01.rvdata2', size: 4096 }, { name: 'Save02.rvdata2', size: 4096 }],
        };
      }
      if (url.pathname === '/api/rpg/vxace/save') {
        const saveName = url.searchParams.get('save');
        if (holdSave) return new Promise((_, reject) => { rejectSave = reject; });
        if (allSavesCorrupt) throw makeApiError('vxace_parse_error', 400);
        return {
          save_name: saveName,
          current_location: {map_id: 7, map_name: '起点', x: 1, y: 2},
          pending_transfer: {from_map_id: 7, map_id: 1, x: 88, y: 99},
          gold: saveName === 'Save02.rvdata2' ? 777 : 500,
          steps: 10,
          map_id: 1,
          map_name: currentGame === 'C:\\GameB' ? 'B城' : 'A村',
          player: { x: 1, y: 2, move_speed: 4, through: false },
          system: { encounter_disabled: false, save_disabled: false, menu_disabled: false, formation_disabled: false },
          actors: [{ actor_id: 1, name: 'Hero', nickname: '', level: 10, hp: 100, mp: 50, in_party: true }],
          inventory: { items: [], weapons: [], armors: [], formats: { items: 'hash', weapons: 'hash', armors: 'hash' } },
          switches: { storage: 'array', total: 150, on_count: 1 },
          variables: { storage: 'array', total: 150, non_zero_count: 1 },
        };
      }
      if (url.pathname === '/api/rpg/vxace/backups') {
        if (currentGame === 'C:\\GameZero' || currentGame === 'C:\\GameNoBackup') return { items: [] };
        if (currentGame === 'C:\\GameB') {
          return {
            items: [{ backup_rel_path: '_versions/20261219_mutate/Save02.rvdata2', target_name: 'Save02.rvdata2', tag: '20261219_mutate', size: 2048, mtime: '2026-12-19T20:00:00' }],
          };
        }
        return {
          items: [{ backup_rel_path: 'Save/_versions/20261219_gold/Save01.rvdata2', scope: 'save', target_name: 'Save01.rvdata2', tag: '20261219_gold', size: 4096, mtime: '2026-12-19T19:30:00' }],
        };
      }
      if (url.pathname === '/api/rpg/vxace/switches') {
        if (failRows) throw makeApiError('vxace_parse_error');
        const off = Number(url.searchParams.get('offset') || 0);
        const save = url.searchParams.get('save');
        const id = off === 100 ? 105 : 1;
        return { offset: off, total_matched: 150, items: [{ id, name: `${save}-SW${id}`, value: id === 105 ? sw105Val : true }] };
      }
      if (url.pathname === '/api/rpg/vxace/variables') {
        if (failRows) throw makeApiError('vxace_parse_error');
        const off = Number(url.searchParams.get('offset') || 0);
        const save = url.searchParams.get('save');
        const id = off === 100 ? 108 : 1;
        return { offset: off, total_matched: 150, items: [{ id, name: `${save}-VAR${id}`, value: id }] };
      }
      if (url.pathname === '/api/rpg/vxace/database') {
        const kind = url.searchParams.get('kind');
        if (kind === 'sounds') {
          return { items: [{ index: 0, label: 'Cursor', name: soundsMuted ? '' : 'Cursor1', volume: 80, pitch: 100, muted: soundsMuted }] };
        }
        if (kind === 'maps') {
          return { items: [{ id: 1, name: currentGame === 'C:\\GameB' ? 'B地图' : 'A地图', parent_id: 0, order: 1 }] };
        }
        return { items: [] };
      }
      if (url.pathname === '/api/rpg/vxace/wash_names') {
        assert.equal(body.expected_game_dir, currentGame);
        return { changed: false, conflicts: [{ reason: 'shared_link_external_ref' }] };
      }
      if (url.pathname === '/api/rpg/vxace/mutate') {
        if (mismatch) throw makeApiError('workspace_mismatch', 409);
        if (holdWrite) await new Promise(resolve => { finishWrite = resolve; });
        if (mutateNoOp) {
          return { dry_run: false, applied: false, changed: false, patch_count: 0, backup_rel_path: null, changes: [], conflicts: [] };
        }
        if (body.operations?.switches?.['105'] !== undefined) {
          sw105Val = Boolean(body.operations.switches['105']);
        }
        return { dry_run: false, applied: true, changed: true, patch_count: 1, backup_rel_path: newBackup || 'Save/_versions/20261219_gold/Save01.rvdata2', changes: [{ field: 'gold', before: 500, after: 100500 }], conflicts: [] };
      }
      if (url.pathname === '/api/rpg/vxace/sounds') {
        soundsMuted = true;
        return { dry_run: false, applied: true, changed: true, patch_count: 1, backup_rel_path: 'Data/_versions/20261219_se/System.rvdata2',
          backup_rel_paths: ['Data/_versions/20261219_se/System.rvdata2', 'Data/_versions/20261219_dx/DataEx.rvdata2'], changes: [{ index: 0, field: 'name', before: 'Cursor1', after: '' }], conflicts: [] };
      }
      if (url.pathname === '/api/rpg/vxace/restore') {
        if (body.backup_rel_paths) {
          soundsMuted = false;
          return { ok: true, restored: true, items: body.backup_rel_paths.map(path => ({
            scope: 'data', backup_rel_path: path, restored: true,
          })), pre_restore_rel_paths: body.backup_rel_paths.map(p => p.replace('20261219_', 'pre_')) };
        }
        const isData = body.backup_rel_path.startsWith('Data/');
        if (isData) soundsMuted = false;
        else sw105Val = false;
        return {
          restored: true,
          dry_run: false,
          scope: isData ? 'data' : 'save',
          target_name: isData ? 'System.rvdata2' : 'Save01.rvdata2',
          backup_rel_path: body.backup_rel_path,
          pre_restore_rel_path: isData ? 'Data/_versions/20261219_pre/System.rvdata2' : 'Save/_versions/20261219_pre/Save01.rvdata2',
        };
      }
      if (url.pathname === '/api/rpg/vxace/diff') {
        return {
          has_changes: true,
          gold: { before: 500, after: 777, delta: 277, changed: true },
          steps: { before: 10, after: 20, delta: 10, changed: true },
          map: { before: { map_id: 1 }, after: { map_id: 1 }, changed: false },
          current_location: { before: { map_id: 7, x: 1, y: 2 }, after: { map_id: 7, x: 1, y: 2 } },
          pending_transfer: { changed: true, before: null, after: { map_id: 9, x: 31, y: 47 } },
          player: { move_speed: { before: 4, after: 6 }, through: { before: false, after: true } },
          system: { encounter_disabled: { before: false, after: true } },
          switches: [],
          variables: [],
          inventory: { items: [], weapons: [], armors: [] },
          actors: [{ actor_id: 1, changes: { hp: { before: 100, after: 200 } } }],
        };
      }
      if (url.pathname === '/api/rpg/mvmz/scan') return { targets: [] };
      if (url.pathname === '/api/rpg/mvmz/launch') return { port: 19224, exe_name: 'Game.exe' };
      if (url.pathname === '/api/rpg/mvmz/connect') {
        statusMvConnected = true;
        return { engine: 'MZ', rpgmaker_version: '1.8.0', game_title: '实时MZ', ws_url: 'ws://127.0.0.1:9222/devtools/page/1' };
      }
      if (url.pathname === '/api/rpg/mvmz/inspect') {
        return { engine: 'MZ', engine_version: '1.8.0', title: '实时MZ', gold: 1000, map_id: 1, map_name: '序章', player: { x: 1, y: 1, move_speed: 4, through: false }, system: { encounter_disabled: false, save_enabled: true, menu_enabled: true } };
      }
      if (url.pathname === '/api/rpg/mvmz/jct') {
        return new Promise(resolve => { pendingJctResolve = () => resolve({ format_version: '1.0', meta: { app_name: 'rpgmaker_mvmz' }, table: { addresses: [{}], commands: [{}] }, checksum: '1234567890abcdef' }); });
      }
      throw new Error('Unhandled route: ' + url.pathname);
    },
  };

  mod.activate(ctx);
  const host = new MockElement('div');
  const cleanup = panelSpec.mount(ctx, host);
  await flush();

  const dirInput = allNodes(host).find(n => n.tagName === 'input' && n.placeholder.includes('游戏文件夹'));
  const toastMsg = allNodes(host).find(n => n.className === 'jz-rpg-toast-msg');
  const alertBox = allNodes(host).find(n => n.className === 'jz-rpg-alert');

  // 打开 GameA 并解锁
  dirInput.value = 'C:\\GameA';
  findButton(host, '自动识别并打开').click();
  await flush();
  findButtonIncludes(host, '点击解锁修改').click();
  await flush();

  assert.ok(host.textContent.includes('预约传送') && host.textContent.includes('(88, 99)'));
  // P1-1: 快捷面板「恢复上次备份」读取 target_name + tag
  const quickRestoreBtn = findButtonIncludes(host, '恢复上次备份');
  assert.ok(quickRestoreBtn, 'Expected quick restore backup card');
  assert.ok(quickRestoreBtn.textContent.includes('Save01.rvdata2'), `Expected target_name in backup card, got: ${quickRestoreBtn.textContent}`);
  assert.ok(quickRestoreBtn.textContent.includes('20261219_gold'));

  // P2: 金币框 Enter 提交 + changed === false 不误报留底
  mutateNoOp = true;
  const goldInput = allNodes(host).find(n => n.tagName === 'input' && n.placeholder.includes('目标金币'));
  assert.ok(goldInput, 'Expected gold input');
  goldInput.value = '500';
  goldInput.triggerKey('Enter');
  await flush();
  assert.ok(toastMsg.textContent.includes('未产生数据变化'), `Expected no-op notice, got: ${toastMsg.textContent}`);
  const undoBtn = findButtonIncludes(host, '撤销');
  assert.ok(undoBtn && undoBtn.hidden, 'No-op write must NOT expose undo button');
  mutateNoOp = false;

  findButtonIncludes(host, '一键洗中文名').click();
  await flush();
  assert.ok(toastMsg.textContent.includes('冲突'));
  mismatch = true;
  findButton(host, '+10万').click();
  await flush();
  assert.ok(alertBox.textContent.includes('游戏已更换'));
  mismatch = false;
  const slot = allNodes(host).find(n => n.getAttribute('aria-label') === 'VX Ace 存档槽');
  holdSave = true;
  slot.value = 'Save02.rvdata2';
  slot.onchange();
  await flush();
  const writes = () => calls.filter(c => c.pathname.endsWith('/mutate')).length;
  const beforeSwitch = writes();
  findButton(host, '+10万').click();
  await flush();
  assert.equal(writes(), beforeSwitch, 'Writes blocked while reading a new slot');
  holdSave = false;
  rejectSave(makeApiError('vxace_parse_error', 400));
  await flush();
  assert.equal(slot.value, 'Save01.rvdata2');

  // A pending slot change and an unsuccessful open must leave the original slot selected.
  holdSave = true;
  slot.value = 'Save02.rvdata2';
  slot.onchange();
  await flush();
  failOpen = true;
  dirInput.value = 'BrokenGame';
  findButton(host, '自动识别并打开').click();
  await flush();
  failOpen = false;
  holdSave = false;
  rejectSave(makeApiError('vxace_parse_error'));
  await flush();
  assert.equal(slot.value, 'Save01.rvdata2', 'Failed open must restore the last valid slot');

  // 真实写盘产生撤销路径
  findButton(host, '+10万').click();
  await flush();
  assert.ok(!undoBtn.hidden, 'Real write should show undo button');

  holdSave = true;
  newBackup = 'Save/_versions/latest/Save01.rvdata2';
  findButton(host, '+10万').click();
  await flush();
  assert.ok(!undoBtn.hidden);
  holdSave = false;
  rejectSave(makeApiError('vxace_parse_error'));
  await flush();
  undoBtn.click();
  await flush();
  assert.equal(calls.filter(c => c.pathname.endsWith('/restore')).at(-1).body.backup_rel_path, newBackup);
  newBackup = '';

  // P0-3: 高级与开关第 2 页修改稳停第 2 页且不误清 varOffset，撤销重载当前页，切存档重载新档
  findButton(host, '⚙️ 高级与开关').click();
  await flush();
  const nextButtons = allNodes(host).filter(n => n.tagName === 'button' && n.textContent === '下一页');
  assert.equal(nextButtons.length, 2, 'Expected switches & variables next-page buttons');
  nextButtons[0].click(); // switches -> offset 100
  nextButtons[1].click(); // variables -> offset 100
  await flush();

  const swCallsBeforeMut = calls.filter(c => c.pathname === '/api/rpg/vxace/switches').length;
  findButton(host, '设为 ON').click();
  await flush();
  const swCallsAfterMut = calls.filter(c => c.pathname === '/api/rpg/vxace/switches');
  assert.equal(swCallsAfterMut.length, swCallsBeforeMut + 1);
  assert.ok(swCallsAfterMut[swCallsAfterMut.length - 1].search.includes('offset=100'), 'Switch mutation on page 2 MUST stay on offset=100');

  // 点击 Toast 撤销 (scope === 'save') -> 立即重载当前页 offset=100 的开关与变量
  const swBeforeUndo = calls.filter(c => c.pathname === '/api/rpg/vxace/switches').length;
  const varBeforeUndo = calls.filter(c => c.pathname === '/api/rpg/vxace/variables').length;
  undoBtn.click();
  await flush();
  const swAfterUndo = calls.filter(c => c.pathname === '/api/rpg/vxace/switches');
  const varAfterUndo = calls.filter(c => c.pathname === '/api/rpg/vxace/variables');
  assert.equal(swAfterUndo.length, swBeforeUndo + 1);
  assert.equal(varAfterUndo.length, varBeforeUndo + 1);
  assert.ok(swAfterUndo[swAfterUndo.length - 1].search.includes('offset=100'));
  assert.ok(varAfterUndo[varAfterUndo.length - 1].search.includes('offset=100'));

  // 切存档 Save01 -> Save02 -> 立即重载 Save02 offset=0
  const saveSelect = allNodes(host).find(n => n.tagName === 'select' && n.getAttribute('aria-label') === 'VX Ace 存档槽');
  assert.ok(saveSelect);
  const oldSwitch = findButton(host, '设为 ON');
  const oldVariable = allNodes(host).find(n => n.getAttribute('aria-label') === '变量 108 新值');
  assert.ok(oldVariable && oldSwitch);
  failRows = true;
  saveSelect.value = 'Save02.rvdata2';
  saveSelect.onchange();
  assert.ok(!allNodes(host).includes(oldSwitch) && !allNodes(host).includes(oldVariable));
  await flush();
  const lastSwCall = calls.filter(c => c.pathname === '/api/rpg/vxace/switches').at(-1);
  assert.ok(lastSwCall.search.includes('save=Save02.rvdata2') && lastSwCall.search.includes('offset=0'), 'Save switch must reload sw_var for Save02 at offset 0');

  assert.ok(!host.textContent.includes('Save01.rvdata2-SW105'));
  assert.ok(!host.textContent.includes('Save01.rvdata2-VAR108'));
  assert.ok(!allNodes(host).includes(oldVariable) && !allNodes(host).includes(oldSwitch));
  const countBeforeStale = writes();
  oldSwitch.click();
  await flush();
  assert.equal(writes(), countBeforeStale);
  failRows = false;

  // 切换到系统音效子页 -> 静音 -> 撤销 (scope === 'data') 强制重载 sounds
  findButtonIncludes(host, '系统音效微调').click();
  await flush();
  const soundsBeforeUndo = calls.filter(c => c.pathname === '/api/rpg/vxace/database' && c.search.includes('kind=sounds')).length;
  findButton(host, '静音').click();
  await flush();
  assert.equal(
    calls.filter(c => c.pathname === '/api/rpg/vxace/database' && c.search.includes('kind=sounds')).length,
    soundsBeforeUndo + 1,
  );
  const beforeBatch = calls.filter(c => c.pathname.endsWith('/restore')).length;
  undoBtn.click();
  await flush();
  assert.equal(
    calls.filter(c => c.pathname === '/api/rpg/vxace/database' && c.search.includes('kind=sounds')).length,
    soundsBeforeUndo + 2,
    'Data-scope undo MUST force reload visible sounds tab',
  );

  const restores = calls.filter(c => c.pathname.endsWith('/restore'));
  assert.equal(restores.length, beforeBatch + 1, 'Both sounds must be restored by one request');
  assert.ok(!('backup_rel_path' in restores.at(-1).body));
  assert.deepEqual(restores.at(-1).body.backup_rel_paths,
    ['Data/_versions/20261219_se/System.rvdata2', 'Data/_versions/20261219_dx/DataEx.rvdata2']);
  for (const call of calls.filter(c => /vxace\/(mutate|sounds|restore)$/.test(c.pathname))) {
    assert.equal(call.body.expected_game_dir, currentGame);
  }

  // P2: Diff 渲染 diff.player 与 diff.system 明细小表
  findButton(host, '🗺️ 地图与对比').click();
  await flush();
  findButton(host, '一键对比差异').click();
  await flush();
  const hostTextAfterDiff = host.textContent;
  assert.ok(hostTextAfterDiff.includes('(31, 47)'));
  assert.ok(hostTextAfterDiff.includes('当前：#7') && hostTextAfterDiff.includes('(88, 99)'));
  assert.ok(hostTextAfterDiff.includes('玩家与系统状态变化'));
  assert.ok(hostTextAfterDiff.includes('移动速度'));
  assert.ok(hostTextAfterDiff.includes('穿墙模式'));
  assert.ok(hostTextAfterDiff.includes('禁止遇敌'));

  // P0-2 + P1-3 + P1-8 + P2: 同引擎切换至 GameB (save_in_root=true, Save01损坏优先选Save02)
  // 1) 清空撤销按钮防跨游戏 404；2) 地图页自动 forceEnter 重载 B地图；3) 自动选 Save02；4) 备份页显示 _versions/ 与「存档」徽章
  const staleMute = findButtonIncludes(host, '一键静音刺耳菜单音');
  const staleGold = findButton(host, '+10万');
  const soundWrites = () => calls.filter(c => c.pathname.endsWith('/sounds')).length;
  const preOpenWrites = [writes(), soundWrites()];
  const mapsBeforeSwitch = calls.filter(c => c.pathname === '/api/rpg/vxace/database' && c.search.includes('kind=maps')).length;
  dirInput.value = 'C:\\GameB';
  findButton(host, '自动识别并打开').click();
  await flush();
  assert.equal(typeof resumeLibrary, 'function');
  assert.ok(!allNodes(host).includes(staleMute) && !allNodes(host).includes(staleGold));
  staleMute.click();
  staleGold.click();
  const advancedMute = findButtonIncludes(host, '一键静音');
  assert.ok(advancedMute);
  advancedMute.click();
  await flush();
  assert.deepEqual([writes(), soundWrites()], preOpenWrites);
  resumeLibrary();
  await flush();
  assert.ok(alertBox.textContent.includes('游戏库未能保存'), alertBox.textContent);
  staleMute.click();
  staleGold.click();
  await flush();
  assert.deepEqual([writes(), soundWrites()], preOpenWrites);
  assert.ok(undoBtn.hidden, 'Switching game MUST clear and hide undo button');
  assert.equal(saveSelect.value, 'Save02.rvdata2', 'Must prefer first healthy save without error');
  assert.equal(
    calls.filter(c => c.pathname === '/api/rpg/vxace/database' && c.search.includes('kind=maps')).length,
    mapsBeforeSwitch + 1,
    'Same-engine game switch must trigger active tab onTabEnter()',
  );
  assert.ok(host.textContent.includes('B地图'));

  findButton(host, '⚙️ 高级与开关').click();
  await flush();
  findButtonIncludes(host, '历史备份与一键回滚').click();
  await flush();
  const backupsText = host.textContent;
  assert.ok(backupsText.includes('留底到 _versions/ 与 Data/_versions/'), 'save_in_root=true should show _versions/ instead of Save/_versions/');
  assert.ok(backupsText.includes('存档'), 'resolveBackupScope must recognize _versions/ prefix as save');

  // P0-2 + P2: 切换至 0 备份游戏确认无跨游戏撤销残留 + 0 存档引导文案 + 全坏档不跳过 refreshVxBackups
  findButton(host, '⚡ 快捷修改').click();
  await flush();
  // 先在 GameB 做一次写入以生成 lastUndoBackupRel，再切到无备份游戏 C:\GameNoBackup
  findButton(host, '+10万').click();
  await flush();
  assert.ok(!undoBtn.hidden, 'Write on GameB should expose undo button');

  const restoreCard = findButtonIncludes(host, '恢复上次备份');
  assert.ok(restoreCard.textContent.includes('Save01.rvdata2'), restoreCard.textContent);
  restoreCard.click();
  await flush();
  assert.ok(calls.filter(c => c.pathname.endsWith('/restore')).at(-1).body.backup_rel_path.endsWith('/Save01.rvdata2'));
  holdWrite = true;
  findButton(host, '+10万').click();
  await flush();
  assert.equal(typeof finishWrite, 'function');
  dirInput.value = 'C:\\GameNoBackup';
  findButton(host, '自动识别并打开').click();
  await flush();
  const reads = calls.length;
  finishWrite();
  await flush();
  assert.equal(calls.length, reads, 'Late write must not refresh the new workspace');
  assert.ok(undoBtn.hidden, 'Switching to GameNoBackup must clear lastUndoBackupRel and hide undo button');
  const noBakBtn = findButtonIncludes(host, '恢复上次备份');
  assert.ok(noBakBtn && noBakBtn.disabled, 'Zero-backup game must disable restore button (no leak from previous game)');

  dirInput.value = 'C:\\GameZero';
  findButton(host, '自动识别并打开').click();
  await flush();
  assert.ok(host.textContent.includes('但当前暂无存档'), 'Zero-save VX Ace game must render dedicated empty guide');

  const backupsBeforeCorrupt = calls.filter(c => c.pathname === '/api/rpg/vxace/backups').length;
  dirInput.value = 'C:\\GameCorrupt';
  findButton(host, '自动识别并打开').click();
  await flush();
  assert.equal(
    calls.filter(c => c.pathname === '/api/rpg/vxace/backups').length,
    backupsBeforeCorrupt + 1,
    'Corrupt save parse error MUST NOT skip refreshVxBackups()',
  );
  assert.ok(alertBox.textContent.includes('Marshal 解析失败'));

  // P1-5 + P2: 手动连接端口框 Enter 提交 + 双引擎活跃时刷新不切回 vxace + loadMvJct 独立计数器 + downloadMvJct 延迟释放 Blob
  const manualPortIn = allNodes(host).find(n => n.tagName === 'input' && n.placeholder === '9222');
  assert.ok(manualPortIn);
  manualPortIn.value = '9222';
  manualPortIn.triggerKey('Enter');
  await flush();
  assert.ok(findButton(host, 'MV・MZ 实时').getAttribute('aria-selected') === 'true');

  dirInput.value = 'SecondMZ';
  findButton(host, '自动识别并打开').click();
  await flush();
  assert.ok(findButton(host, '带调试端口启动并自动连接'));
  assert.ok(alertBox.textContent.includes('游戏库未能保存'));
  assert.ok(host.textContent.includes('第二款') && host.textContent.includes('Steam'));

  findButton(host, '带调试端口启动并自动连接').click();
  await flush();
  await runNextTimeout();
  assert.equal(calls.filter(c => c.pathname.endsWith('/connect')).at(-1).body.port, 19224);

  // 双引擎同时在线时点顶栏「刷新」-> 保持 mvmz 模式不被强拉回 vxace
  findButton(host, '刷新').click();
  await flush();
  assert.equal(findButton(host, 'MV・MZ 实时').getAttribute('aria-selected'), 'true', 'refreshStatus must preserve active mvmz mode');

  // P2: loadMvJct 使用独立 jctGen，并发 refreshStatus 不会取消 JCT 生成，downloadMvJct 延迟释放 Blob URL
  findButton(host, '⚙️ 高级与开关').click();
  await flush();
  findButtonIncludes(host, '便携预设').click();
  await flush();
  findButtonIncludes(host, '生成 .jct.json').click();
  await flush();
  assert.ok(typeof pendingJctResolve === 'function');
  // 并发触发 refreshStatus（递增 gen）
  findButton(host, '刷新').click();
  await flush();
  // 完成 JCT 响应 -> 不应被 gen 竞态吞掉
  pendingJctResolve();
  await flush();
  const dlBtn = findButton(host, '下载 .jct.json');
  assert.ok(dlBtn && !dlBtn.disabled, 'loadMvJct must use independent counter unaffected by refreshStatus');
  dlBtn.click();
  await flush();
  assert.equal(createdBlobUrls.length, 1);
  assert.equal(revokedBlobUrls.length, 0, 'Blob URL must be revoked asynchronously, not synchronously');
  await runNextTimeout();
  assert.equal(revokedBlobUrls.length, 1, 'Blob URL should be revoked after delay');

  // P1-5: 后端双向断开后 refreshStatus 执行 else 复位分支
  statusVxLoaded = false;
  statusMvConnected = false;
  findButton(host, '刷新').click();
  await flush();
  assert.ok(allNodes(host).some(n => n.className === 'jz-rpg-engine-badge' && n.textContent.includes('等待打开游戏')));

  cleanup();
  assert.equal(activeIntervals.size, 0);
  assert.equal(activeTimeouts.size, 0);
}

URL.createObjectURL = origCreateObjectURL;
URL.revokeObjectURL = origRevokeObjectURL;
console.log('REDTEAM_R2_FRONTEND_REGRESSIONS_OK');
"""
        proc = subprocess.run(
            [self.node_bin, "--input-type=module", "-", str(JS_PATH)],
            input=script,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=25,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Redteam R2 frontend regressions failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("REDTEAM_R2_FRONTEND_REGRESSIONS_OK", proc.stdout)


class WorkbenchStaticMountTests(unittest.TestCase):
    """验证真实 JizaiWebWorkbench 挂载 ui_plugin/ 目录后的 manifest、静态资源与 CSP 响应头。"""

    def test_workbench_serves_rpg_studio_assets_with_strict_csp(self) -> None:
        try:
            from jizaihou.bridges.web_ui import JizaiWebWorkbench, _CSP
            from jizaihou.engine import JizaiEngine
        except ImportError:
            self.skipTest("jizaihou is not installed in this environment")

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        env_patch = patch.dict(
            os.environ,
            {"JIZAIHOU_DISABLE_PLUGINS": "0", "JIZAIHOU_DISABLED_PLUGINS": ""},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        engine = JizaiEngine(home=Path(tmp.name) / "home", load_plugins=False, drivers=[])
        self.addCleanup(engine.close)
        with patch("jizaihou.bridges.web_ui._BUILTIN_UI_PLUGINS", ()):
            ui = JizaiWebWorkbench(
                engine,
                token="rpg-ui-test-token",
                plugin_dirs=[UI_PLUGIN_DIR],
            ).start()
        self.addCleanup(ui.close)

        def fetch(path: str, *, auth: bool = True) -> tuple[int, dict[str, str], bytes]:
            conn = http.client.HTTPConnection(ui.host, ui.port, timeout=3)
            try:
                headers = {"Authorization": "Bearer rpg-ui-test-token"} if auth else {}
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                return resp.status, dict(resp.getheaders()), resp.read()
            finally:
                conn.close()

        code, _, body = fetch("/api/ui/manifest")
        self.assertEqual(code, 200)
        manifest = json.loads(body.decode("utf-8"))
        rpg_rec = next((p for p in manifest["plugins"] if p["id"] == "rpg_studio"), None)
        self.assertIsNotNone(rpg_rec)
        self.assertEqual(rpg_rec["status"], "active")
        self.assertEqual(rpg_rec["title"], "RPG Studio")
        self.assertEqual(rpg_rec["order"], 36)
        self.assertEqual(rpg_rec["module_url"], "/ext/rpg_studio/rpg.js")

        for asset_url, expected_ctype in (
            ("/ext/rpg_studio/rpg.js", "text/javascript; charset=utf-8"),
            ("/ext/rpg_studio/rpg_dom.js", "text/javascript; charset=utf-8"),
            ("/ext/rpg_studio/rpg_quick.js", "text/javascript; charset=utf-8"),
            ("/ext/rpg_studio/rpg_views.js", "text/javascript; charset=utf-8"),
            ("/ext/rpg_studio/rpg.css", "text/css; charset=utf-8"),
        ):
            status, headers, payload = fetch(asset_url, auth=False)
            self.assertEqual(status, 200, asset_url)
            self.assertEqual(headers.get("Content-Type"), expected_ctype)
            self.assertEqual(headers.get("Content-Security-Policy"), _CSP)
            self.assertGreater(len(payload), 0)


if __name__ == "__main__":
    unittest.main()
