<h1 align="center">Jizai RPG（自在法 · RPG Studio）</h1>

<p align="center">
  <strong>面向 RPG Maker VX Ace / MV / MZ 的零依赖修改与存档工作台，采用非商业源码可见许可。无需 DLL 注入，VX Ace 支持写前全量回读校验、自动留底备份与一键撤销（<code>v0.1.0</code>）。</strong>
</p>

<p align="center">
  <a href="https://github.com/zanex-dev/jizai-rpg/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/zanex-dev/jizai-rpg/actions/workflows/ci.yml/badge.svg" /></a>
  <a href="pyproject.toml"><img alt="Version 0.1.0" src="https://img.shields.io/badge/Version-0.1.0-38bdf8?style=flat-square" /></a>
  <a href="pyproject.toml"><img alt="Python 3.15+ (0 deps)" src="https://img.shields.io/badge/Python-3.15%2B%20(0%20deps)-3776AB?style=flat-square&logo=python&logoColor=white" /></a>
  <a href="LICENSE"><img alt="License: PolyForm NC 1.0" src="https://img.shields.io/badge/License-PolyForm%20NC%201.0-e11d48?style=flat-square" /></a>
  <img alt="Loopback Only" src="https://img.shields.io/badge/Network-127.0.0.1%20only-059669?style=flat-square" />
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong> · <a href="AGENTS.md">架构导览</a> · <a href="https://github.com/zanex-dev/jizaihou">自在法底座 (<code>jizaihou</code>)</a>
</p>

玩 RPG Maker 单机游戏时，想调金币、加道具、看隐藏开关，给打了汉化补丁的老存档洗回中文名、静音刺耳的菜单提示音，或者在 MV / MZ 里随时开穿墙和禁遇敌——却不想安装来路不明的闭源修改器或注入式外挂？

**`jizai-rpg`** 是零依赖通用软件桥接微内核 [**自在法（`jizaihou`）**](https://github.com/zanex-dev/jizaihou) 的官方 **RPG 游戏语义扩展套件**。它采用 Python `>= 3.15` 纯标准库（零第三方运行时依赖）编写，全程源码可见、仅在本机回环（`127.0.0.1`）运行，并将作为独立面板直接挂载进自在法 Web 工作台（后续更多游戏语义插件也会共享同一套自在法 Web 工作台，一次装底座、多游戏复用）。

👉 想立刻开玩？跳到 [30 秒快速上手](#-30-秒快速上手)，或直接 [复制给 AI 助手帮你装](#-懒得敲命令复制给-ai-助手帮你装)。

> 💡 **阅读提示**：分割线以上是面向 RPG Maker 玩家的白话功能说明、30 秒上手与坦诚边界；分割线以下是 VX Ace 离线命令行工具、Python 编程接口以及给开发者/审计者的架构与安全细节。

## ✨ `v0.1.0` 核心亮点

### 1. MTool 风格 Web 工作台（`jizai-rpg ui`）
- **统一游戏库与引擎自动识别**：贴入任意 RPG Maker 游戏文件夹路径，一键自动识别 **VX Ace / MV / MZ** 并收入「最近打开的游戏」，下次点卡片直达，无需手选引擎。
- **5 大玩家视角标签页 + 23 条专属路由**：围绕真实游玩动线设计——**⚡ 快捷修改**（金币/移速/穿墙/禁遇敌/全队满血满蓝/洗名/静音）、**🎒 物品装备**、**👥 角色队伍**、**🗺️ 地图与对比**、**⚙️ 高级与开关**，底层由 **23 条 `/api/rpg/*` 静态路由** 驱动，复杂调试参数收纳在可折叠开发者抽屉里，不打扰日常游玩。
- **顶栏 `🔒 / 🔓` 安全锁与即时撤销**：默认处于只读保护状态，点击顶栏安全锁即可解锁修改（15 分钟有效，可随时重新上锁）；VX Ace 每次落盘后自动弹出**一键撤销 Toast**，改错秒回退。

### 2. RPG Maker VX Ace（RGSS3 / `.rvdata2`）离线无损改档
- **游戏根目录与 `Save/` 子目录双兼容**：无论是放在 `Save/Save01.rvdata2` 还是直接散落在游戏根目录下的存档文件，均可自动扫描识别与安全读写。
- **标准与魔改背包通吃**：同时支持原版 VX Ace `Hash` 背包与常见汉化/魔改工程中的 **`USERCLASS Item_List` / `Item_Data{@item_number}`** 背包结构，以及 `Array` / `Hash` 两种开关与变量容器。
- **玩家刚需一键工具**：
  - **一键洗中文名**：打了汉化补丁后老存档里角色名还是日文？一键从 `Data/Actors.rvdata2` 同步角色名与称号，并内置共享 Ruby Marshal `LINK` 冲突防护，绝不误伤无关文本。
  - **一键静音刺耳音效**：默认一键静音菜单游标/确定/取消/蜂鸣/读档等刺耳系统提示音（Web 工作台一键静音默认 `0,1,2,3`，CLI `vxace mute` 默认 `0,1,2,3,6`），并智能同步 `Data/DataEx.rvdata2` 缓存。
  - **双存档对比（Diff）**：并排对比两份存档的金币、步数、所在地图、背包、角色、开关与变量变化，轻松定位隐藏分支与触发条件。
- **写前全量回读校验 + 自动留底备份**。VX Ace 写盘前会在内存中完整回读 Ruby Marshal 4.8 数据，校验通过后将原文件备份至 `_versions/`，再逐文件原子替换。工作台支持一键撤销和历史备份恢复。

### 3. RPG Maker MV / MZ 零注入实时接管 + `.jct.json`
- **零 DLL 注入，官方 NW.js 一键拉起**：不修改游戏本体文件、不挂钩系统进程——自动识别游戏目录下的官方 NW.js 可执行文件（如 `Game.exe`），以 Chromium/NW.js 原生回环调试参数（`--remote-debugging-port=<端口> --remote-debugging-address=127.0.0.1`）一键启动并接管；也可一键扫描本机已在运行的 MV/MZ 调试端口直接连入。
- **全项实时热改**：游戏中实时调金币、物品/武器/防具、角色等级与属性、全队一键满血满蓝恢复、移速、穿墙、禁遇敌/存档/菜单标志、地图传送、开关与变量——改完在游戏内正常存档即可永久保留。
- **便携 `.jct.json` 攻略预设**：一键导出兼容 [`jizaihou`](https://github.com/zanex-dev/jizaihou) 生态的 `.jct.json` 便携预设包，便于跨设备复用与分享。

## 🚀 30 秒快速上手

本套件与母项目 [**自在法（`jizaihou`）**](https://github.com/zanex-dev/jizaihou) 均采用 Python `>= 3.15` 纯标准库编写，**零第三方运行时依赖**。如果本机尚未安装 Python `3.15`，推荐使用 [`uv`](https://docs.astral.sh/uv/) 一条命令创建隔离环境，不污染系统原有 Python。

### 第 1 步：准备 Python `3.15` 虚拟环境

```powershell
# Windows (PowerShell) — 使用 uv 秒建 Python 3.15 环境
uv venv .venv --python 3.15
.\.venv\Scripts\Activate.ps1
```

```bash
# Linux / macOS — 使用 uv 秒建 Python 3.15 环境
uv venv .venv --python 3.15
source .venv/bin/activate
```

### 第 2 步：安装自在法底座（`jizaihou`）与 `jizai-rpg`

```bash
# 使用 uv（推荐，零第三方运行时依赖）
uv pip install --no-deps "git+https://github.com/zanex-dev/jizaihou.git"
uv pip install --no-deps "git+https://github.com/zanex-dev/jizai-rpg.git"

# 若你已将本仓库克隆到本地，可把第二条替换为可编辑安装：
# uv pip install --no-deps -e .
```

> 若系统已自带 Python `3.15+` 与 `pip`，直接将上面的 `uv pip install` 换成 `python -m pip install` 即可。

### 第 3 步：启动 Web 工作台

```bash
# 默认管理员模式：自动分配本机空闲回环端口并打开浏览器
jizai-rpg ui

# 只读安全模式：只允许查看、分析与存档对比，锁死全部写接口
jizai-rpg ui --host 127.0.0.1 --port 0 --no-browser --read-only
```

浏览器打开后，直接把任意 RPG Maker 游戏文件夹路径贴进顶部输入框，点击 **「自动识别并打开」** 即可开始！

## 🤖 懒得敲命令？复制给 AI 助手帮你装

如果你平时使用 Claude Code、Codex、Cursor、Antigravity、Trae 等带终端能力的 AI 助手，直接把下面整段话复制发给它即可：

```text
请帮我在当前目录下安装并启动非商业源码可见工具 jizai-rpg（自在法 RPG Maker 修改与存档工作台）：
1. 检查本机是否已有 Python 3.15+；如果没有，请用 uv 创建一个独立的 .venv（uv venv .venv --python 3.15），不要改动系统全局 Python。
2. 在该虚拟环境中以零第三方依赖模式依次安装自在法底座与本插件：
   - https://github.com/zanex-dev/jizaihou.git （--no-deps）
   - https://github.com/zanex-dev/jizai-rpg.git （--no-deps）
3. 运行 `jizai-rpg --version` 核验安装成功，然后启动 `jizai-rpg ui`（仅限本机 127.0.0.1 回环，自动打开浏览器工作台）并告诉我打开的本地地址。
```

## 🧪 坦诚说明：`v0.1.0` 的真实边界

- **VX Ace 需具备未加密的 `Data/` 目录**：VX Ace 模式直接解析磁盘上的未加密 `Data/*.rvdata2`（用于加载道具/角色/地图中文名以及静音系统音效）。如果某款游戏把数据库封装在加密归档 `Game.rgss3a` 中且目录下没有解包后的 `Data/`，本套件坚持洁净室与零破解原则，不内置任何解密/拆包器，需先在目录中具备未加密 `Data/`。另外，体积超过 `16 MiB` 的 `Data/DataEx.rvdata2` 缓存默认跳过同步以防卡顿，只有显式开启同步或传 `--sync-dataex` 时才会写入。
- **MV / MZ 为运行期实时接管**：MV / MZ 模式通过官方 NW.js 本机回环 CDP 接口在游戏运行时实时读写游戏对象，**不离线解改加密的 `.rpgsave` / `.rmmzsave` 存档文件**。请在工作台内点击「带调试端口启动并自动连接」拉起游戏（或手动启动游戏时附带 `--remote-debugging-port=<端口> --remote-debugging-address=127.0.0.1`），修改数值后在游戏内正常存档即可永久保存。
- **仅限本机单机，严锁回环**：工作台 HTTP 服务与 CDP 通道全部硬拒绝非回环地址（仅允许 `127.0.0.1` / `localhost` / `::1`），不支持也严禁用于任何联网或多人竞技场景。

---

## 🛠️ VX Ace 离线命令行工具（CLI）

除了图形化 Web 工作台，命令行也提供完整的 VX Ace 离线只读分析与无损改档指令。所有写操作默认处于 **干跑预演（dry-run）** 模式，只有显式附加 `--apply` 才会先备份再落盘：

```bash
# 查看游戏目录摘要、DataEx 缓存与存档列表（支持 --json）
jizai-rpg vxace summary /path/to/MyVxAceGame --json

# 检查单个存档的结构化快照
jizai-rpg vxace inspect /path/to/MyVxAceGame Save01.rvdata2

# 对比两个存档的数值、开关、变量与背包差异
jizai-rpg vxace diff /path/to/MyVxAceGame Save01.rvdata2 Save02.rvdata2

# 一键洗中文名（先干跑预演，确认后再 --apply）
jizai-rpg vxace wash /path/to/MyVxAceGame Save01.rvdata2
jizai-rpg vxace wash /path/to/MyVxAceGame Save01.rvdata2 --apply

# 静音刺耳系统 UI 音效（默认索引 0,1,2,3,6；超 16 MiB DataEx 需显式 --sync-dataex）
jizai-rpg vxace mute /path/to/MyVxAceGame --indices 0,1,2,3,6
jizai-rpg vxace mute /path/to/MyVxAceGame --indices 0,1,2,3,6 --apply --sync-dataex
```

## 🐍 Python 编程接口

顶层包采用 PEP 562 懒加载导出，单独使用 VX Ace / MV / MZ 核心引擎时不强制依赖运行中的 `jizaihou` 工作台实例：

```python
from jizai_rpg import (
    MvMzCdpAdapter,
    VxAceWorkspace,
    build_mvmz_jct_bundle,
)

# 1. VX Ace 离线解析、备份列表与安全回滚
ws = VxAceWorkspace("/path/to/MyVxAceGame")
print(ws.summary()["game_title"])
if (ws.save_dir / "Save01.rvdata2").is_file():
    snap = ws.inspect_save("Save01.rvdata2")
backups = ws.list_backups(limit=20)

# 2. 导出兼容 jizaihou 的 MV/MZ 便携 .jct.json 攻略预设
bundle = build_mvmz_jct_bundle(app_name="my_rpg_mz", author="player")
```

安装可选依赖 `jizaihou` 后，可将面板和 23 条路由挂载到已有的 `engine` 实例。

```python
from jizaihou.bridges.web_ui import JizaiWebWorkbench
from jizai_rpg import UI_PLUGIN_DIR, attach_to_engine

attach_to_engine(engine)
with JizaiWebWorkbench(engine, plugin_dirs=[str(UI_PLUGIN_DIR)]) as workbench:
    print(workbench.url)
    input("Press Enter to stop")
```

## 🧱 架构、路由与安全边界

| 模块 | 职责与核心能力 |
| --- | --- |
| `jizai_rpg/marshal48.py` | 纯标准库 Ruby Marshal 4.8 编解码器与原位字节补丁引擎：精确字节跨度追踪、`LINK` 引用解析、裸字符串 UTF-8 IVAR 无损升级、写盘前强制全量回读校验（`apply_byte_patches(..., verify=True)`）。 |
| `jizai_rpg/vxace.py` | VX Ace 工作区引擎（`VxAceWorkspace`）：游戏根目录与 `Save/` 双兼容扫描、数据库/存档/开关/变量/Diff 读取、标准 `Hash` 与魔改 `Item_List`/`Item_Data` 背包修改、防 `LINK` 冲突洗名、系统音效静音与 `DataEx.rvdata2` 同步、`_versions/` 留底与安全回滚。 |
| `jizai_rpg/mvmz.py` | MV / MZ 实时 CDP 适配器（`MvMzCdpAdapter`）：仅限本机回环 `ws://`、严格类型/范围校验（拒把 `bool` 当 `int`）、纯 ES5 IIFE JSON 转义防注入、`.jct.json` 便携预设生成（`build_mvmz_jct_bundle`）。 |
| `jizai_rpg/workbench_plugin.py` | 自在法 Web 工作台后端插件（`PLUGIN_NAME="rpg_studio"`）：注册 **23 条精确静态 `/api/rpg/*` 路由**（14 只读 + 9 管理/写接口，覆盖状态/布防、统一游戏库、引擎自动识别、VX Ace 读写与备份恢复、MV/MZ 回环扫描/官方 NW.js 启动/连接/实时修改与 JCT 导出）。 |
| `jizai_rpg/ui_plugin/` | 严格 CSP 模块化前端插件（`rpg.js` / `rpg_dom.js` / `rpg_quick.js` / `rpg_views.js` / `rpg.css`）：纯 DOM 构造，零 `innerHTML`/`outerHTML`/`eval`/`Function`/内联 `<style>`/`style=`/`.style`/外部链接/`localStorage`/`sessionStorage`。 |
| `jizai_rpg/cli.py` | 统一命令行入口 `jizai-rpg`：`ui` 回环工作台启动器与 `vxace summary|inspect|diff|wash|mute` 子命令。 |

**确定性安全边界**：
- **零第三方运行时依赖**：`dependencies = []`，全部功能仅使用 Python `>= 3.15` 标准库，杜绝外部 `pip` 供应链风险。
- **VX Ace 写入铁律**：单段 `.rvdata2` 文件名校验阻断路径穿越；任何写入先内存全量回读验证，再无覆盖留底至 `_versions/`，最后 `os.replace` 原子写盘；回滚备份前也会先留一份回滚前快照。
- **全链路工作台门控**：继承自在法回环 Host/Origin 校验与管理员/只读双 Bearer 令牌隔离；全部写接口（含 `dry_run=True`）强制校验作用域与有效期（最长 `900s`）的单一 `X-Jizai-Arm` 布防头并写入 `engine.audit_ledger` SHA-256 审计链；停机钩子自动回收全部 CDP 会话；遵守 `JIZAIHOU_DISABLE_PLUGINS` / `JIZAIHOU_DISABLED_PLUGINS` 禁用不导入语义。

更多模块符号路标与单测映射请参阅 [AGENTS.md](AGENTS.md)。

## ✅ 测试验证

```bash
python -B -W error::ResourceWarning -m unittest discover -s tests -v
```

<!-- license-std:start block="readme-license-zh" -->
## 许可证

- **许可协议**：[`PolyForm-Noncommercial-1.0.0`](LICENSE)（非商业源码可见许可；[官方原文](https://polyformproject.org/licenses/noncommercial/1.0.0)）。超出 Permitted Purpose 的使用须事先取得 [`zanex-dev`](https://github.com/zanex-dev) 书面授权。

**外部贡献**：欢迎通过 Issue 交流与反馈；在未事先签署允许 `zanex-dev` 进行商业双许可的书面贡献者授权协议前，本仓库暂不合并外部代码 PR，也不直接采纳通过 Issue、Discussion 或其他渠道提交的外部可版权代码/文档补丁（无书面协议时仅可基于事实性问题反馈独立实现）。
<!-- license-std:end -->
