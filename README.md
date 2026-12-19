<h1 align="center">Jizai RPG (RPG Studio)</h1>

<p align="center">
  <strong>Zero-dependency, source-available save editor &amp; live trainer workbench for RPG Maker VX Ace / MV / MZ for noncommercial use. No DLL injection. VX Ace supports full pre-write verification, automatic backups and one-click undo (<code>v0.1.0</code>).</strong>
</p>

<p align="center">
  <a href="https://github.com/zanex-dev/jizai-rpg/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/zanex-dev/jizai-rpg/actions/workflows/ci.yml/badge.svg" /></a>
  <a href="pyproject.toml"><img alt="Version 0.1.0" src="https://img.shields.io/badge/Version-0.1.0-38bdf8?style=flat-square" /></a>
  <a href="pyproject.toml"><img alt="Python 3.15+ (0 deps)" src="https://img.shields.io/badge/Python-3.15%2B%20(0%20deps)-3776AB?style=flat-square&logo=python&logoColor=white" /></a>
  <a href="LICENSE"><img alt="License: PolyForm NC 1.0" src="https://img.shields.io/badge/License-PolyForm%20NC%201.0-e11d48?style=flat-square" /></a>
  <img alt="Loopback Only" src="https://img.shields.io/badge/Network-127.0.0.1%20only-059669?style=flat-square" />
</p>

<p align="center">
  <strong>English</strong> · <a href="README_ZH.md">简体中文</a> · <a href="AGENTS.md">Architecture Map</a> · <a href="https://github.com/zanex-dev/jizaihou">Jizaihou Base (<code>jizaihou</code>)</a>
</p>

Want to tweak gold, inventory, party stats, or hidden switches in single-player RPG Maker games, sync translated actor names into older saves, mute harsh menu sound effects, or toggle walk-through-walls and no-encounters live in MV / MZ — without running closed-source trainers or DLL injectors?

**`jizai-rpg`** is the official **RPG game semantic extension suite** built on top of [**Jizaihou (`jizaihou`)**](https://github.com/zanex-dev/jizaihou), our zero-dependency universal software bridge microkernel. Written in pure Python `>= 3.15` standard library (`dependencies = []`), it runs strictly on loopback (`127.0.0.1`) with full source visibility and plugs straight into `JizaiWebWorkbench` — the same shared Web Workbench that future Jizaihou game plugins will plug into.

👉 Ready to try it? Jump to [30-Second Quick Start](#-30-second-quick-start), or [copy a ready-made prompt for your AI assistant](#-prefer-not-to-touch-the-terminal-let-your-ai-assistant-install-it).

> 💡 **Reading Guide**: Everything above the horizontal rule is written for RPG Maker players (plain-language features, 30-second setup, and honest boundaries). Below the rule you will find the full VX Ace offline CLI, Python API, and architecture/security details.

## ✨ What's in `v0.1.0`

### 1. MTool-Style Web Workbench (`jizai-rpg ui`)
- **Unified Game Library & Engine Auto-Detection**: Paste any RPG Maker folder path and click **Auto-Detect & Open** — automatically identifies **VX Ace / MV / MZ** and remembers your recent games for one-click access next time.
- **5 Player-First Views Powered by 23 Routes**: Organized around how players actually play — **Quick Trainer** (gold, move speed, walk-through, no-encounters, full-party heal, name wash, harsh-SFX mute), **Inventory**, **Actors & Party**, **Map & Save Diff**, and **Advanced / Switches & Variables**, backed by **23 static `/api/rpg/*` routes** with developer knobs tucked inside a collapsible drawer.
- **Top-Bar `🔒 / 🔓` Safety Lock & Instant Undo**: Opens read-only by default to prevent accidental edits. Unlock writes with one click (15-minute auto-renewing window, re-lock anytime); every VX Ace save write pops an **instant Undo toast** so you can roll back in one click.

### 2. RPG Maker VX Ace (RGSS3 / `.rvdata2`) Lossless Offline Editor
- **Dual Save Layout Support (Game Root & `Save/`)**: Automatically discovers and edits `.rvdata2` save files whether a game stores them inside `Save/` or directly in the game root directory.
- **Standard & Modded Container Support**: Handles both vanilla VX Ace `Hash` inventories and modded **`USERCLASS Item_List` / `Item_Data{@item_number}`** inventories, plus both `Array` and `Hash` switch/variable stores.
- **Essential One-Click Player Utilities**:
  - **One-Click Actor Name Wash**: Syncs updated translated actor names and nicknames from `Data/Actors.rvdata2` into older saves while guarding against shared Ruby Marshal `LINK` collisions.
  - **One-Click Harsh UI Sound Muting**: Mutes jarring default system sounds (cursor, OK, cancel, buzzer, Load — Web workbench one-click mute defaults to `0,1,2,3`; CLI `vxace mute` defaults to `0,1,2,3,6`) with smart `Data/DataEx.rvdata2` cache synchronization.
  - **Save-to-Save Diff**: Compares two saves across gold, steps, map, inventory, actors, switches, and variables to pinpoint hidden flags and story triggers.
- **Full Pre-Write Verification & Automatic Backups**: Every write runs a full in-memory Ruby Marshal 4.8 round-trip verification before touching disk, archives an untouched copy into `_versions/`, and swaps atomically via `os.replace` — with one-click Undo and full backup history restore in the UI.

### 3. RPG Maker MV / MZ Zero-Injection Live Takeover + `.jct.json`
- **Zero DLL Injection — One-Click Official NW.js Launch**: Never patches game binaries or injects DLLs. Detects the official NW.js executable (e.g. `Game.exe`) in your game folder and launches it cleanly with Chromium/NW.js's built-in loopback debugging flags (`--remote-debugging-port=<port> --remote-debugging-address=127.0.0.1`), or scans already-running loopback debug ports and connects in one click.
- **Full Live Runtime Editing**: Adjust gold, items/weapons/armors, actor levels & stats, one-click full-party HP/MP/state recovery, movement speed, walk-through, encounter/save/menu flags, map teleportation, switches, and variables live — then save normally in-game to keep changes permanently.
- **Portable `.jct.json` Presets**: Export portable `.jct.json` bundles compatible with [`jizaihou`](https://github.com/zanex-dev/jizaihou) for sharing and repeatable workflows.

## 🚀 30-Second Quick Start

Both `jizai-rpg` and its base microkernel [**Jizaihou (`jizaihou`)**](https://github.com/zanex-dev/jizaihou) use pure Python `>= 3.15` stdlib (**zero third-party runtime dependencies**). If you do not have Python `3.15` installed yet, [`uv`](https://docs.astral.sh/uv/) sets up an isolated environment in seconds without touching your system Python.

### Step 1: Create a Python `3.15` Virtual Environment

```powershell
# Windows (PowerShell) — instant Python 3.15 venv with uv
uv venv .venv --python 3.15
.\.venv\Scripts\Activate.ps1
```

```bash
# Linux / macOS — instant Python 3.15 venv with uv
uv venv .venv --python 3.15
source .venv/bin/activate
```

### Step 2: Install the `jizaihou` Base and `jizai-rpg`

```bash
# With uv (recommended, zero third-party runtime deps)
uv pip install --no-deps "git+https://github.com/zanex-dev/jizaihou.git"
uv pip install --no-deps "git+https://github.com/zanex-dev/jizai-rpg.git"

# If you already cloned this repository locally, replace the second line with:
# uv pip install --no-deps -e .
```

> Already have Python `3.15+` with `pip`? Just replace `uv pip install` with `python -m pip install`.

### Step 3: Launch the Web Workbench

```bash
# Admin mode (auto-assigns a free loopback port and opens your browser)
jizai-rpg ui

# Read-only mode (inspect & diff only; locks all write routes)
jizai-rpg ui --host 127.0.0.1 --port 0 --no-browser --read-only
```

Paste any RPG Maker game folder path into the top bar, click **Auto-Detect & Open**, and you are ready to go.

## 🤖 Prefer Not to Touch the Terminal? Let Your AI Assistant Install It

If you use an AI coding assistant with terminal access (Claude Code, Codex, Cursor, Antigravity, Windsurf, etc.), just copy and paste this prompt:

```text
Please install and launch the noncommercial, source-available tool jizai-rpg (Jizaihou RPG Maker save editor & live workbench) in my current directory:
1. Check if Python 3.15+ is available; if not, use `uv` to create an isolated `.venv` (`uv venv .venv --python 3.15`) without modifying my system Python.
2. Inside that virtual environment, install the base microkernel and plugin with zero third-party runtime dependencies:
   - `git+https://github.com/zanex-dev/jizaihou.git` (`--no-deps`)
   - `git+https://github.com/zanex-dev/jizai-rpg.git` (`--no-deps`)
3. Verify the installation with `jizai-rpg --version`, then launch `jizai-rpg ui` on loopback `127.0.0.1` so it opens the local Web Workbench in my browser, and share the local URL.
```

## 🧪 Honest Boundaries (`v0.1.0`)

- **VX Ace Requires an Unencrypted `Data/` Directory**: VX Ace mode reads unencrypted `Data/*.rvdata2` database files directly from disk (to resolve item/actor/map names and patch system sounds). If a game packs its database inside an encrypted `Game.rgss3a` archive with no extracted `Data/` folder, this suite stays strictly clean-room and does not bundle any decryptor or unpacker — ensure an unencrypted `Data/` directory is present first. In addition, `Data/DataEx.rvdata2` caches larger than `16 MiB` are skipped by default to avoid stalls unless you explicitly opt in (`--sync-dataex` / `sync_dataex_large=True`).
- **MV / MZ Is Live Runtime Takeover (Not Offline Save Decryption)**: MV / MZ mode inspects and mutates the live game state over official NW.js loopback CDP rather than unpacking or rewriting `.rpgsave` / `.rmmzsave` files offline. Launch the game from the workbench (or manually with `--remote-debugging-port=<port> --remote-debugging-address=127.0.0.1`), apply your edits live, and save normally inside the game to persist them.
- **Strictly Local Single-Player (Loopback-Only)**: Both the Web Workbench and CDP transport hard-reject non-loopback hosts (`127.0.0.1`, `localhost`, `::1` only). Never use with online or multiplayer games.

---

## 🛠️ VX Ace Offline CLI

All mutating CLI commands default to **dry-run** and never modify files on disk unless `--apply` is explicitly passed:

```bash
# Workspace, DataEx.rvdata2 cache, and save list summary (supports --json)
jizai-rpg vxace summary /path/to/MyVxAceGame --json

# Inspect a single save snapshot
jizai-rpg vxace inspect /path/to/MyVxAceGame Save01.rvdata2

# Diff two saves across gold, steps, map, switches, variables, inventory, and actors
jizai-rpg vxace diff /path/to/MyVxAceGame Save01.rvdata2 Save02.rvdata2

# Sync actor names & nicknames from Data/Actors.rvdata2 (preview first, then apply)
jizai-rpg vxace wash /path/to/MyVxAceGame Save01.rvdata2
jizai-rpg vxace wash /path/to/MyVxAceGame Save01.rvdata2 --apply

# Mute harsh UI sounds in Data/System.rvdata2 (default indices: 0,1,2,3,6)
jizai-rpg vxace mute /path/to/MyVxAceGame --indices 0,1,2,3,6
jizai-rpg vxace mute /path/to/MyVxAceGame --indices 0,1,2,3,6 --apply --sync-dataex
```

## 🐍 Programmatic Python API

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

With the optional `jizaihou` dependency installed, mount the panel and 23 routes on an existing `engine` instance.

```python
from jizaihou.bridges.web_ui import JizaiWebWorkbench
from jizai_rpg import UI_PLUGIN_DIR, attach_to_engine

attach_to_engine(engine)
with JizaiWebWorkbench(engine, plugin_dirs=[str(UI_PLUGIN_DIR)]) as workbench:
    print(workbench.url)
    input("Press Enter to stop")
```

## 🧱 Architecture, Routes & Security Boundaries

| Module | Responsibility |
| --- | --- |
| `jizai_rpg/marshal48.py` | Pure-stdlib Ruby Marshal 4.8 codec & in-place byte patcher: exact byte-span tracking, `LINK` resolution, lossless UTF-8 IVAR upgrades, and mandatory pre-write round-trip verification (`apply_byte_patches(..., verify=True)`). |
| `jizai_rpg/vxace.py` | VX Ace workspace engine (`VxAceWorkspace`): dual root + `Save/` discovery, database/save/switch/variable/diff reads, vanilla `Hash` and modded `Item_List`/`Item_Data` mutations, shared-`LINK`-guarded name washing, system sound muting + `DataEx.rvdata2` sync, and `_versions/` backup/restore. |
| `jizai_rpg/mvmz.py` | MV / MZ live CDP adapter (`MvMzCdpAdapter`): loopback-only `ws://`, strict type/range checks (rejects `bool` as `int`), pure ES5 IIFE JSON-escaped expressions with zero JS injection, and `.jct.json` preset export (`build_mvmz_jct_bundle`). |
| `jizai_rpg/workbench_plugin.py` | Jizai Web Workbench backend plugin (`PLUGIN_NAME="rpg_studio"`): registers **23 exact static `/api/rpg/*` routes** (14 read-only + 9 admin/write routes covering status/arming, game library, auto-detect, VX Ace read/write/backup/restore, and MV/MZ scan/launch/connect/inspect/mutate/JCT). |
| `jizai_rpg/ui_plugin/` | Strict-CSP modular frontend (`rpg.js`, `rpg_dom.js`, `rpg_quick.js`, `rpg_views.js`, `rpg.css`): pure DOM construction with zero `innerHTML`/`outerHTML`/`eval`/`Function`/inline `<style>`/`style=`/`.style`/external URLs/`localStorage`/`sessionStorage`. |
| `jizai_rpg/cli.py` | Unified `jizai-rpg` CLI: `ui` loopback workbench launcher and `vxace summary|inspect|diff|wash|mute`. |

**Deterministic Safety Invariants**:
- **Zero Third-Party Runtime Dependencies**: `dependencies = []` on Python `>= 3.15` standard library — zero external `pip` supply-chain surface.
- **VX Ace Write Safety**: Single-segment `.rvdata2` filename validation blocks path traversal; every write verifies a full Marshal 4.8 round-trip in memory, backs up to `_versions/`, and commits atomically via `os.replace`; restores also snapshot the current file first.
- **End-to-End Workbench Gating**: Inherits loopback Host/Origin checks and admin/read-only dual Bearer tokens; every write route (including `dry_run=True`) enforces a single scoped `X-Jizai-Arm` header (up to `900s` TTL) and logs to `engine.audit_ledger` (SHA-256 hash chain); stop hooks tear down live CDP sessions cleanly; obeys `JIZAIHOU_DISABLE_PLUGINS` / `JIZAIHOU_DISABLED_PLUGINS` without importing submodules when disabled.

See [AGENTS.md](AGENTS.md) for the complete module map, large-file symbol guide, and test matrix.

## ✅ Verification

```bash
python -B -W error::ResourceWarning -m unittest discover -s tests -v
```

<!-- license-std:start block="readme-license-en" -->
## License

- **License**: [`PolyForm-Noncommercial-1.0.0`](LICENSE) (Noncommercial Source-Available; [official text](https://polyformproject.org/licenses/noncommercial/1.0.0)). Uses outside its Permitted Purpose require prior written authorization from [`zanex-dev`](https://github.com/zanex-dev).

**External Contributions**: Feedback and bug reports via Issues are welcome. Without a prior written contributor license agreement granting `zanex-dev` commercial dual-licensing rights, external code pull requests are not merged and external copyrightable patches or contributions submitted via Issues, Discussions, or other channels are not incorporated (factual feedback may be independently re-implemented).
<!-- license-std:end -->
