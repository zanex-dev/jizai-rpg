<h1 align="center">Jizai RPG（自在法 · RPG Studio）</h1>

<p align="center">
  <strong>对比两份 RPG Maker VX Ace 存档，或在 MV / MZ 游戏运行时查看和调整角色、背包与金币。</strong>
</p>

<p align="center">
  <a href="https://github.com/zanex-dev/jizai-rpg/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/zanex-dev/jizai-rpg/actions/workflows/ci.yml/badge.svg" /></a>
  <a href="pyproject.toml"><img alt="Version 0.2.0" src="https://img.shields.io/badge/Version-0.2.0-38bdf8?style=flat-square" /></a>
  <a href="pyproject.toml"><img alt="Python 3.15+ (0 deps)" src="https://img.shields.io/badge/Python-3.15%2B%20(0%20deps)-3776AB?style=flat-square&logo=python&logoColor=white" /></a>
  <a href="LICENSE"><img alt="License: PolyForm NC 1.0" src="https://img.shields.io/badge/License-PolyForm%20NC%201.0-e11d48?style=flat-square" /></a>
  <img alt="Loopback Only" src="https://img.shields.io/badge/Network-127.0.0.1%20only-059669?style=flat-square" />
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong> · <a href="https://github.com/zanex-dev/jizai-rpg/blob/523855c4c24f346f7adfcacf502c2a6de1f82fa5/README_ZH.md"><strong>📖 阅读原文</strong></a> · <a href="CHANGELOG_ZH.md">更新日志</a> · <a href="AGENTS.md">架构导览</a> · <a href="https://github.com/zanex-dev/jizaihou">自在法底座 (<code>jizaihou</code>)</a>
</p>

过完一段剧情回到村口，守卫终于让路了。想知道是哪一步起了作用？如果你有剧情前后的两份 VX Ace 存档，可以把它们放在一起看，找出变动的开关、变量和物品。

这个小工具只适合在自己电脑上玩单机游戏。**不清楚游戏用的是哪个版本？** 打开下面的工作台，贴上游戏文件夹的路径，点「自动识别并打开」就好。

| 游戏版本 | 需要准备什么 | 能做什么 |
| --- | --- | --- |
| VX Ace | 有未加密 `Data/System.rvdata2` 的游戏目录，存档在根目录或 `Save/` 下 | 离线查看、比较和编辑 `.rvdata2`。改写前备份，可撤销 |
| MV / MZ | 支持本机调试连接的 NW.js 版游戏 | 连接运行中的游戏，查看角色、道具和地图。要保留修改，请在游戏里另存一份 |

三款引擎的存档都能整份备份和恢复。只有 VX Ace 支持离线编辑存档里的单项数据。工具不解包 `Game.rgss3a`，不支持联网或多人游戏。

<a id="start"></a><a id="-30-秒快速上手"></a>

## 先用只读模式打开工作台

准备 Git 和带 pip 的 Python 3.15 或更高版本。在一个空文件夹里打开终端，按系统选一组命令。它们会创建独立环境，安装[自在法](https://github.com/zanex-dev/jizaihou)和本插件，再打开工作台。

**Windows PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-deps "git+https://github.com/zanex-dev/jizaihou.git" "git+https://github.com/zanex-dev/jizai-rpg.git"
.\.venv\Scripts\jizai-rpg.exe ui --read-only
```

**macOS 或 Linux**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --no-deps "git+https://github.com/zanex-dev/jizaihou.git" "git+https://github.com/zanex-dev/jizai-rpg.git"
.venv/bin/jizai-rpg ui --read-only
```

看到顶栏「只读令牌（仅查看）」就可以试了。浏览器没自动打开时，复制终端输出的完整本机地址到浏览器。地址里带访问令牌，请自己保管。用完在终端按 `Ctrl+C` 退出。

### 对比一次 VX Ace 存档

1. 粘贴游戏目录，点「自动识别并打开」。能看到游戏名和存档列表，就说明目录选对了。
2. 进入「地图与对比」，分别选剧情前和剧情后的存档 A、B。
3. 点「一键对比差异」。先看发生变化的开关，再看物品和变量。两次存档之间可能发生了很多事，差异只能帮你缩小范围。

### 连接 MV / MZ，或允许修改

只读模式可以扫描已开放本机调试端口的游戏窗口。**如果想从工作台启动游戏，或者需要改数据**，先按 `Ctrl+C` 退出，去掉最后一条命令中的 `--read-only` 再运行。新页面仍默认上锁，确认游戏目录后再点顶栏「解锁修改」。

- **MV / MZ**　选「带调试端口启动并自动连接」，进游戏读档，确认界面上的角色和金币对应当前进度。也可以连接已经启动的调试窗口。改动直接作用于当前游戏，先保留一个独立存档。可导出 `.jct.json` 预设。
- **VX Ace**　可以改金币和背包，或把 `Data/Actors.rvdata2` 中翻译后的角色名同步到旧档。写入前程序会校验文件，把原件放进 `_versions/`。改错时点「撤销」或恢复备份。修改系统音效会影响游戏数据库，范围比单个存档更大。

<details>
<summary>让 AI 助手帮忙安装的提示词</summary>

```text
请在当前目录用独立的 Python 3.15+ 虚拟环境安装 zanex-dev/jizaihou 和 zanex-dev/jizai-rpg。
先检查 Git、Python 和 pip。运行 jizai-rpg --version，确认版本后用 jizai-rpg ui --read-only 打开本机工作台。
游戏目录由我自己选择。不要修改游戏或存档。
```

</details>

## VX Ace 命令行参考

离线使用 VX Ace 命令只需安装 `jizai-rpg`。`vxace live` 和 `vxace scout --live` 需要 Windows 和 `jizaihou` v0.11.0 或更高版本。两个命令都依赖 `NativeProcessSlot.scan_struct`。以下命令假定虚拟环境已激活，或将 `jizai-rpg` 换成上面对应的完整程序路径。把示例路径和存档文件名换成自己的。`wash` 和 `mute` 默认只预览，**加 `--apply` 就会写入文件**。`Data/DataEx.rvdata2` 超过 16 MiB 时默认跳过缓存同步，只有指定 `--sync-dataex` 才会同步。

```bash
# 查看游戏目录摘要、DataEx 缓存与存档列表（支持 --json）
jizai-rpg vxace summary /path/to/MyVxAceGame --json

# 检查单个存档的结构化快照
jizai-rpg vxace inspect /path/to/MyVxAceGame Save01.rvdata2

# 对比两个存档的数值、开关、变量与背包差异
jizai-rpg vxace diff /path/to/MyVxAceGame Save01.rvdata2 Save02.rvdata2

# 预览把游戏数据库中的角色名同步到旧档后的变化，确认后再用 --apply
jizai-rpg vxace wash /path/to/MyVxAceGame Save01.rvdata2
# jizai-rpg vxace wash /path/to/MyVxAceGame Save01.rvdata2 --apply

# 静音刺耳系统 UI 音效（默认索引 0,1,2,3,6；超 16 MiB DataEx 需显式 --sync-dataex）
jizai-rpg vxace mute /path/to/MyVxAceGame --indices 0,1,2,3,6
# jizai-rpg vxace mute /path/to/MyVxAceGame --indices 0,1,2,3,6 --apply --sync-dataex
```

<details>
<summary>开发者参考 · Python 接口、工作台路由和测试</summary>

## Python 编程接口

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

安装可选依赖 `jizaihou` 后，可将面板和 32 条路由挂载到已有的 `engine` 实例。

```python
from jizaihou.bridges.web_ui import JizaiWebWorkbench
from jizai_rpg import UI_PLUGIN_DIR, attach_to_engine

attach_to_engine(engine)
with JizaiWebWorkbench(engine, plugin_dirs=[str(UI_PLUGIN_DIR)]) as workbench:
    print(workbench.url)
    input("Press Enter to stop")
```

## 架构、路由与安全边界

| 模块 | 职责与核心能力 |
| --- | --- |
| `jizai_rpg/marshal48.py` | 纯标准库 Ruby Marshal 4.8 编解码器与原位字节补丁引擎：精确字节跨度追踪、`LINK` 引用解析、裸字符串 UTF-8 IVAR 无损升级、写盘前强制全量回读校验（`apply_byte_patches(..., verify=True)`）。 |
| `jizai_rpg/vxace.py` | VX Ace 工作区引擎（`VxAceWorkspace`）：游戏根目录与 `Save/` 双兼容扫描、数据库/存档/开关/变量/Diff 读取、标准 `Hash` 与魔改 `Item_List`/`Item_Data` 背包修改、防 `LINK` 冲突洗名、系统音效静音与 `DataEx.rvdata2` 同步、`_versions/` 留底与安全回滚。 |
| `jizai_rpg/mvmz.py` | MV / MZ 实时 CDP 适配器（`MvMzCdpAdapter`）：仅限本机回环 `ws://`、严格类型/范围校验（拒把 `bool` 当 `int`）、纯 ES5 IIFE JSON 转义防注入、`.jct.json` 便携预设生成（`build_mvmz_jct_bundle`）。 |
| `jizai_rpg/workbench_plugin.py` | `rpg_studio` 插件注册 **32 条 `/api/rpg/*` 路由**（20 条只读、12 条管理员专用），覆盖游戏库、引擎识别、VX Ace 分析与编辑、MV/MZ 会话与 JCT 导出，以及存档备份和恢复。 |
| `jizai_rpg/ui_plugin/` | 严格 CSP 模块化前端插件（`rpg.js` / `rpg_dom.js` / `rpg_quick.js` / `rpg_views.js` / `rpg.css`）：纯 DOM 构造，零 `innerHTML`/`outerHTML`/`eval`/`Function`/内联 `<style>`/`style=`/`.style`/外部链接/`localStorage`/`sessionStorage`。 |
| `jizai_rpg/cli.py` | `jizai-rpg ui` 打开本机工作台。`vxace` 支持 `summary`、`inspect`、`diff`、`wash`、`mute`、`live`、`map`、`scout` 和 `doctor`。`backup` 管理存档快照与监控。 |

**写入与访问控制**：
- **运行环境**　插件核心仅使用 Python 3.15+ 标准库。工作台和 VX Ace 实时定位还需安装 `jizaihou`。
- **VX Ace 存档**　直接编辑时会检查 `.rvdata2` 文件名，在内存中校验 Marshal 4.8 数据，将原件备份至 `_versions/`，最后原子替换。可选的存档监控功能将快照保存在游戏目录外。
- **工作台权限**　工作台校验 Host 和 Origin，区分只读令牌与管理员令牌。修改游戏数据、启动游戏和恢复快照还需提供作用域匹配的 `X-Jizai-Arm` 令牌（最长有效 900 秒）。工作台将变更记入 `engine.audit_ledger`，关闭时断开 CDP 会话并停止存档监控。`JIZAIHOU_DISABLE_PLUGINS` 和 `JIZAIHOU_DISABLED_PLUGINS` 可阻止加载已禁用的插件。

更多模块符号路标与单测映射请参阅 [AGENTS.md](AGENTS.md)。

## 测试验证

```bash
python -B -W error::ResourceWarning -m unittest discover -s tests -v
```

</details>

<!-- license-std:start block="readme-license-zh" -->
## 许可证

- **许可协议**：[`PolyForm-Noncommercial-1.0.0`](LICENSE)（非商业源码可见许可；[官方原文](https://polyformproject.org/licenses/noncommercial/1.0.0)）。超出 Permitted Purpose 的使用须事先取得 [`zanex-dev`](https://github.com/zanex-dev) 书面授权。

**外部贡献**：欢迎通过 Issue 交流与反馈；在未事先签署允许 `zanex-dev` 进行商业双许可的书面贡献者授权协议前，本仓库暂不合并外部代码 PR，也不直接采纳通过 Issue、Discussion 或其他渠道提交的外部可版权代码/文档补丁（无书面协议时仅可基于事实性问题反馈独立实现）。
<!-- license-std:end -->
