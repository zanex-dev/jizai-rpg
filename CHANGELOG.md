# Changelog

**English** | [简体中文](CHANGELOG_ZH.md)

## [Unreleased]

## [0.2.0] - 2026-12-29

### VX Ace routes and diagnostics, save snapshots for all three engines

#### Find a route or check an event in VX Ace

- In **地图与对比** (Map and comparison), enter a map ID and starting coordinates to find reachable exits and the shortest walking routes. `jizai-rpg vxace map` also reads projects that split maps across folders beyond ID 999.
- Use `jizai-rpg vxace scout` to search dialogue and choices across connected maps. Add `--save auto` to check event conditions against the latest save. Common events load only when you request them with `--ce`.
- On Windows, `jizai-rpg vxace live` reads the current map, coordinates, gold and step count from a running 32-bit VX Ace game. Use `scout --live` to start there. Both commands use read-only access and require `NativeProcessSlot.scan_struct` from [Jizaihou](https://github.com/zanex-dev/jizaihou) v0.11.0 or later.
- Open **高级与开关 → 运行体检** (Advanced → Diagnostics) or run `jizai-rpg vxace doctor` to check the executable’s large-address flag, save size, map events and `errors.txt`. Windows users can also check memory and handle counts. For an offline report, supply the game folder and `--no-live`.

#### Back up VX Ace, MV and MZ saves

- Automatic backups are **off by default**. Configure each game in **高级与开关** (Advanced), or run `jizai-rpg backup watch <game_dir> --enable` while playing. Use `jizai-rpg backup run <game_dir>` for a single scan. Snapshots stay outside the game folder, skip duplicate content and rotate by count and total size.
- Use `backup list` and `backup diff` to compare two snapshots or a snapshot with the current save. VX Ace shows changes to gold, inventory, switches and variables. MV and MZ show file metadata.
- The CLI previews `backup restore` by default. **Add `--apply` to write the save.** Restoration verifies the snapshot’s SHA-256 checksum and saves a copy of the current file before replacing it.
