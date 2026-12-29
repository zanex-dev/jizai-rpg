# 更新日志

[English](CHANGELOG.md) | **简体中文**

## [Unreleased]

## [0.2.0] - 2026-12-29

### VX Ace 寻路与运行体检，三款引擎均支持存档快照

#### 在 VX Ace 里找路线、查事件

- 在「地图与对比」输入地图编号和起点坐标，就能查看可达出口和最短步行路线。`jizai-rpg vxace map` 也支持读取编号超过 999 的分卷地图。
- 用 `jizai-rpg vxace scout` 在相连的多张地图中搜索对话和选项。加上 `--save auto` 可对照最新存档检查事件触发条件。指定 `--ce` 时才读取公共事件。
- 在 Windows 上，`jizai-rpg vxace live` 可以读取运行中的 32 位 VX Ace 游戏的当前地图、坐标、金币和步数。用 `scout --live` 可从当前位置开始查找。两者均为只读，依赖[自在法](https://github.com/zanex-dev/jizaihou) v0.11.0 或更高版本提供的 `NativeProcessSlot.scan_struct`。
- 打开「高级与开关 → 运行体检」或运行 `jizai-rpg vxace doctor`，可检查主程序的大地址支持标志、存档大小、地图事件和 `errors.txt`。Windows 上还能查看内存占用和句柄数。指定游戏目录并加上 `--no-live` 即可离线检查。

#### 备份 VX Ace、MV 和 MZ 存档

- 自动备份**默认关闭**。可以在「高级与开关」里按游戏设置，或在游玩期间运行 `jizai-rpg backup watch <game_dir> --enable`。只想扫描一次，可用 `jizai-rpg backup run <game_dir>`。快照保存在游戏目录外，按内容去重，并按份数和总容量轮换。
- 通过 `backup list` 和 `backup diff` 可以对比两份快照，也可以对比快照和当前存档。VX Ace 会列出金币、背包、开关和变量的变化。MV 和 MZ 展示文件元数据。
- 命令行的 `backup restore` 默认只预览，**加上 `--apply` 才会写入存档**。恢复时会用 SHA-256 验证快照，覆盖已有存档前先留一份副本。
