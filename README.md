<h1 align="center">Jizai RPG (RPG Studio)</h1>

<p align="center">
  <strong>Compare RPG Maker VX Ace saves or inspect and edit a running MV or MZ game on your own computer.</strong>
</p>

<p align="center">
  <a href="https://github.com/zanex-dev/jizai-rpg/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/zanex-dev/jizai-rpg/actions/workflows/ci.yml/badge.svg" /></a>
  <a href="pyproject.toml"><img alt="Version 0.2.0" src="https://img.shields.io/badge/Version-0.2.0-38bdf8?style=flat-square" /></a>
  <a href="pyproject.toml"><img alt="Python 3.15+ (0 deps)" src="https://img.shields.io/badge/Python-3.15%2B%20(0%20deps)-3776AB?style=flat-square&logo=python&logoColor=white" /></a>
  <a href="LICENSE"><img alt="License: PolyForm NC 1.0" src="https://img.shields.io/badge/License-PolyForm%20NC%201.0-e11d48?style=flat-square" /></a>
  <img alt="Loopback Only" src="https://img.shields.io/badge/Network-127.0.0.1%20only-059669?style=flat-square" />
</p>

<p align="center">
  <strong>English</strong> · <a href="README_ZH.md">简体中文</a> · <a href="https://github.com/zanex-dev/jizai-rpg/blob/523855c4c24f346f7adfcacf502c2a6de1f82fa5/README.md"><strong>📖 Original README</strong></a> · <a href="CHANGELOG.md">Changelog</a> · <a href="AGENTS.md">Architecture Map</a> · <a href="https://github.com/zanex-dev/jizaihou">Jizaihou Base (<code>jizaihou</code>)</a>
</p>

A village guard finally lets you through after a cutscene. Which switch changed? If you saved before and after the scene in VX Ace, compare the two saves to see the switches, variables and items that changed.

Jizai RPG is for single-player games on your own computer. **Unsure which engine your game uses?** Open the workbench below, paste in the path to the game folder and click **自动识别并打开** (Detect and open). The interface is in Chinese.

| Game engine | What you need | What you can do |
| --- | --- | --- |
| VX Ace | An unpacked `Data/System.rvdata2` file and saves in the game folder or `Save/` | View, compare and edit `.rvdata2` saves offline, with backups and undo |
| MV / MZ | An NW.js game that supports local debugging | Inspect the party, inventory and map while playing. Save to another slot in the game to keep changes |

Jizai RPG can back up and restore whole saves for all three engines. Offline editing of individual fields is limited to VX Ace. The tool does not unpack `Game.rgss3a`. Online and multiplayer games are unsupported.

<a id="start"></a><a id="-30-second-quick-start"></a>

## Open the workbench in read-only mode

You’ll need Git and Python 3.15 or later with pip. Open a terminal in a fresh folder. These commands create a virtual environment, install [Jizaihou](https://github.com/zanex-dev/jizaihou) and its RPG plugin, then open the workbench in your browser.

**Windows PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-deps "git+https://github.com/zanex-dev/jizaihou.git" "git+https://github.com/zanex-dev/jizai-rpg.git"
.\.venv\Scripts\jizai-rpg.exe ui --read-only
```

**macOS or Linux**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --no-deps "git+https://github.com/zanex-dev/jizaihou.git" "git+https://github.com/zanex-dev/jizai-rpg.git"
.venv/bin/jizai-rpg ui --read-only
```

Look for **只读令牌（仅查看）** (read-only token) in the top bar. If the browser stays closed, open the full local URL printed in your terminal. Keep that URL private because it contains an access token. Press `Ctrl+C` in the terminal to stop.

### Compare two VX Ace saves

1. Paste your game folder and click **自动识别并打开**. Check the title and save list.
2. Open **地图与对比** (Map and comparison). Choose the save before the scene as A and the later save as B.
3. Click **一键对比差异** (Compare). Check the switches, then look at the items and variables. Several events may have occurred between saves, so treat the differences as clues.

### Connect to MV / MZ or enable editing

Read-only mode can find a game already running with local debugging enabled. **To launch a game from the workbench or edit data**, stop the server and repeat the last command without `--read-only`. The new page starts locked. Confirm the game folder, then click **解锁修改** (Unlock editing) in the top bar.

- **MV / MZ** · Choose **带调试端口启动并自动连接** (Launch and connect), load your game, and check that the party and gold match what’s on screen. You can also connect to a running debug session. Changes affect the live game, so keep a separate save. You can export `.jct.json` presets.
- **VX Ace** · Edit gold and inventory, or sync translated actor names from `Data/Actors.rvdata2` into an older save. The tool checks the file and backs up the original in `_versions/` before writing. Use Undo or restore a backup if needed. Muting system sounds changes the game database and can affect every save.

<details>
<summary>Installation prompt for an AI assistant</summary>

```text
Check Git, Python and pip. In a new Python 3.15+ virtual environment in this folder, install zanex-dev/jizaihou and zanex-dev/jizai-rpg.
Check jizai-rpg --version and open the local workbench with jizai-rpg ui --read-only.
Leave game selection to me and keep all game and save files untouched.
```

</details>

## VX Ace command reference

The offline VX Ace commands need only `jizai-rpg`. For `vxace live` and `vxace scout --live`, use Windows and install `jizaihou` v0.11.0 or later. Both commands require `NativeProcessSlot.scan_struct`. Activate the virtual environment or use the full executable path from above. Substitute your own game folder and save filenames. The `wash` and `mute` commands preview changes by default. **Adding `--apply` writes files.** A `Data/DataEx.rvdata2` cache over 16 MiB is skipped unless you specify `--sync-dataex`.

```bash
# Workspace, DataEx.rvdata2 cache, and save list summary (supports --json)
jizai-rpg vxace summary /path/to/MyVxAceGame --json

# Inspect a single save snapshot
jizai-rpg vxace inspect /path/to/MyVxAceGame Save01.rvdata2

# Diff two saves across gold, steps, map, switches, variables, inventory, and actors
jizai-rpg vxace diff /path/to/MyVxAceGame Save01.rvdata2 Save02.rvdata2

# Sync actor names & nicknames from Data/Actors.rvdata2 (preview first, then apply)
jizai-rpg vxace wash /path/to/MyVxAceGame Save01.rvdata2
# jizai-rpg vxace wash /path/to/MyVxAceGame Save01.rvdata2 --apply

# Mute harsh UI sounds in Data/System.rvdata2 (default indices: 0,1,2,3,6)
jizai-rpg vxace mute /path/to/MyVxAceGame --indices 0,1,2,3,6
# jizai-rpg vxace mute /path/to/MyVxAceGame --indices 0,1,2,3,6 --apply --sync-dataex
```

<details>
<summary>Developer reference · Python API, workbench routes and tests</summary>

## Programmatic Python API

Top-level exports use PEP 562 lazy loading, so offline VX Ace and MV / MZ modules can be imported without instantiating a running `jizaihou` workbench:

```python
from jizai_rpg import (
    MvMzCdpAdapter,
    VxAceWorkspace,
    build_mvmz_jct_bundle,
)

# 1. VX Ace offline inspection and backup discovery
ws = VxAceWorkspace("/path/to/MyVxAceGame")
print(ws.summary()["game_title"])
if (ws.save_dir / "Save01.rvdata2").is_file():
    snap = ws.inspect_save("Save01.rvdata2")
backups = ws.list_backups(limit=20)

# 2. Export a portable jizaihou-compatible MV/MZ .jct.json preset bundle
bundle = build_mvmz_jct_bundle(app_name="my_rpg_mz", author="player")
```

With the optional `jizaihou` dependency installed, mount the panel and 32 routes on an existing `engine` instance.

```python
from jizaihou.bridges.web_ui import JizaiWebWorkbench
from jizai_rpg import UI_PLUGIN_DIR, attach_to_engine

attach_to_engine(engine)
with JizaiWebWorkbench(engine, plugin_dirs=[str(UI_PLUGIN_DIR)]) as workbench:
    print(workbench.url)
    input("Press Enter to stop")
```

## Architecture, Routes & Security Boundaries

| Module | Responsibility |
| --- | --- |
| `jizai_rpg/marshal48.py` | Pure-stdlib Ruby Marshal 4.8 codec & in-place byte patcher: exact byte-span tracking, `LINK` resolution, lossless UTF-8 IVAR upgrades, and mandatory pre-write round-trip verification (`apply_byte_patches(..., verify=True)`). |
| `jizai_rpg/vxace.py` | VX Ace workspace engine (`VxAceWorkspace`): dual root + `Save/` discovery, database/save/switch/variable/diff reads, vanilla `Hash` and modded `Item_List`/`Item_Data` mutations, shared-`LINK`-guarded name washing, system sound muting + `DataEx.rvdata2` sync, and `_versions/` backup/restore. |
| `jizai_rpg/mvmz.py` | MV / MZ live CDP adapter (`MvMzCdpAdapter`): loopback-only `ws://`, strict type/range checks (rejects `bool` as `int`), pure ES5 IIFE JSON-escaped expressions with zero JS injection, and `.jct.json` preset export (`build_mvmz_jct_bundle`). |
| `jizai_rpg/workbench_plugin.py` | The `rpg_studio` plugin registers **32 `/api/rpg/*` routes** (20 read-only and 12 for administrators). These cover the game library, engine detection, VX Ace analysis and editing, MV/MZ sessions and JCT exports, and save backup and recovery. |
| `jizai_rpg/ui_plugin/` | Strict-CSP modular frontend (`rpg.js`, `rpg_dom.js`, `rpg_quick.js`, `rpg_views.js`, `rpg.css`): pure DOM construction with zero `innerHTML`/`outerHTML`/`eval`/`Function`/inline `<style>`/`style=`/`.style`/external URLs/`localStorage`/`sessionStorage`. |
| `jizai_rpg/cli.py` | `jizai-rpg ui` opens the local workbench. `vxace` supports `summary`, `inspect`, `diff`, `wash`, `mute`, `live`, `map`, `scout` and `doctor`. `backup` manages save snapshots and monitoring. |

**Write and access controls**:
- **Runtime** · The plugin core uses the Python 3.15+ standard library. The workbench and live VX Ace position lookup also require `jizaihou`.
- **VX Ace saves** · Direct edits check the `.rvdata2` filename, verify the Marshal 4.8 data in memory, back up the original in `_versions/` and replace it atomically. The optional save watcher stores its snapshots outside the game folder.
- **Workbench access** · The workbench checks Host and Origin and separates read-only and admin tokens. Changing game data, launching a game and restoring a snapshot also require a matching `X-Jizai-Arm` token (valid for up to 900 seconds). The workbench records changes in `engine.audit_ledger` and closes CDP sessions and save watchers on shutdown. `JIZAIHOU_DISABLE_PLUGINS` and `JIZAIHOU_DISABLED_PLUGINS` prevent disabled plugins from loading.

See [AGENTS.md](AGENTS.md) for the complete module map, large-file symbol guide, and test matrix.

## Verification

```bash
python -B -W error::ResourceWarning -m unittest discover -s tests -v
```

</details>

<!-- license-std:start block="readme-license-en" -->
## License

- **License**: [`PolyForm-Noncommercial-1.0.0`](LICENSE) (Noncommercial Source-Available; [official text](https://polyformproject.org/licenses/noncommercial/1.0.0)). Uses outside its Permitted Purpose require prior written authorization from [`zanex-dev`](https://github.com/zanex-dev).

**External Contributions**: Feedback and bug reports via Issues are welcome. Without a prior written contributor license agreement granting `zanex-dev` commercial dual-licensing rights, external code pull requests are not merged and external copyrightable patches or contributions submitted via Issues, Discussions, or other channels are not incorporated (factual feedback may be independently re-implemented).
<!-- license-std:end -->
