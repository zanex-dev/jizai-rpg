// RPG Studio — 自在法 Web 工作台外部插件主壳（VX Ace 离线 + MV/MZ 实时）
// 严格遵守安全内容策略：纯 DOM 构造、零动态代码、零内联样式、零前端持久化

import {
  RPG_EXTRA_API,
  el,
  makeButton,
  makeField,
  makeTable,
  fmtVal,
} from './rpg_dom.js';
import {
  createLauncherBar,
  createQuickPanel,
} from './rpg_quick.js';
import {
  createInventoryView,
  createActorsView,
  createMapDiffView,
  createAdvancedView,
} from './rpg_views.js';

const PLUGIN_ID = 'rpg_studio';
const CSS_LINK_ID = 'jz-rpg-studio-css';
const CSS_HREF = '/ext/rpg_studio/rpg.css';
const RPG_ICON_PATH = 'M6.5 6H17.5C20.1 6 21.4 7.8 21.7 10.5L22 15.2C22.1 17.4 20.1 18.8 18.3 17.7L15.8 16H8.2L5.7 17.7C3.9 18.8 1.9 17.4 2 15.2L2.3 10.5C2.6 7.8 3.9 6 6.5 6ZM5.7 11H9.3M7.5 9.2V12.8M15.3 12.2h0.01M17.7 9.9h0.01';
const HUMAN_ARM_TTL_SEC = 900;
const AUTO_RENEW_THRESHOLD_MS = 60_000;

const BACKEND_ERROR_ZH = Object.freeze({
  workspace_mismatch: '工作台当前打开的游戏已更换，本次写入已取消。请刷新并确认游戏目录',
  library_load_failed: '游戏库读取失败，已暂停写入以保护原文件。请检查文件内容和读取权限',
  library_persist_failed: '游戏库写入失败，条目未移除。请检查磁盘空间与写入权限',
  game_dir_not_found: '找不到该游戏目录，请检查路径是否正确、磁盘是否已挂载',
  invalid_game_dir: '游戏目录路径无效或被安全策略拦截（禁止网络 UNC 路径与非法路径），请粘贴本机绝对目录路径',
  missing_data_dir: '该目录缺少未加密的 Data/ 文件夹；若游戏使用 Game.rgss3a 加密包，请先解包出 Data/ 后再打开',
  data_file_not_found: '缺少必要的游戏数据文件（Data/*.rvdata2），请确认游戏目录完整且未加密',
  not_mvmz_game_dir: '该目录不是 RPG Maker MV / MZ 游戏目录（未检测到 data/System.json 或 www/data/System.json）',
  exe_not_found: '在游戏目录下未找到可启动的 .exe 可执行文件，请检查目录内容或手动选择启动程序',
  invalid_exe_name: '启动程序文件名不合法（仅允许游戏根目录下的 .exe 文件）',
  launch_failed: '启动游戏进程失败，请确认游戏可执行文件未被占用或被安全软件拦截',
  no_free_debug_port: '回环调试端口范围暂无空闲端口，请关闭多余调试会话或手动指定端口',
  vxace_not_loaded: '尚未打开 VX Ace 游戏目录，请先粘贴游戏目录并点击「自动识别并打开」',
  save_not_found: '指定的存档文件不存在或已被移除，请点击刷新重新扫描存档列表',
  invalid_save: '存档文件名格式无效（仅支持单段 .rvdata2 存档文件名）',
  vxace_parse_error: '存档或数据文件 Marshal 解析失败（文件可能损坏或为非标准 RGSS3 格式）',
  save_or_actors_not_found: '存档或 Data/Actors.rvdata2 缺失，无法执行一键洗中文名',
  wash_names_failed: '一键洗中文名执行失败，请检查存档与 Data/Actors.rvdata2 结构是否完整',
  system_data_not_found: '未找到 Data/System.rvdata2，无法读取或修改系统音效',
  invalid_sound_updates: '系统音效修改参数无效（索引 0..23、音量 0..100、音调 50..150）',
  invalid_updates: '提交的音效更新列表格式无效，请刷新页面后重试',
  invalid_mutation: '修改参数不合法或当前游戏状态不允许写入（请检查数值范围；MV/MZ 请确认已进入局内而非标题画面）',
  invalid_operations: '提交的修改操作结构无效，请检查输入项后重试',
  invalid_query_params: '查询筛选参数不合法，请检查分页或关键词后重试',
  backup_not_found: '目标备份文件不存在或已被清理，请点击「刷新备份列表」更新',
  invalid_backup_path: '备份路径格式不合法或超出安全目录边界，已拒绝恢复',
  restore_failed: '备份恢复失败（备份校验未通过或原文件被占用），原文件未受破坏',
  mvmz_not_connected: '尚未连接运行中的 MV / MZ 游戏，请先启动或扫描并连接游戏窗口',
  cdp_discovery_unavailable: '当前工作台未启用 CDP 端口发现服务，请改用手动输入 ws_url 连接',
  cdp_discovery_failed: '扫描本机回环调试端口失败，请确认游戏已带 --remote-debugging-port 启动',
  cdp_target_not_found: '未在指定端口找到可调试的游戏页面，请确认游戏已启动完成并开启回环调试端口',
  cdp_connect_failed: '连接游戏调试端口失败（端口未监听或连接被拒绝），请确认游戏窗口仍在运行',
  cdp_eval_failed: '向游戏窗口执行实时读写超时或连接已断开，请确认游戏未卡死后重新连接',
  mvmz_inspect_failed: '读取游戏实时状态失败（游戏可能尚在启动或标题画面，请进入局内或读档后再点击刷新）',
  ws_url_or_port_required: '请填写回环 CDP 端口号（如 9222）或完整 ws_url',
  invalid_ws_url: '输入的 ws_url 格式不正确，请粘贴完整的回环 WebSocket 调试地址',
  invalid_ws_scheme: '调试地址协议仅支持本机回环 WebSocket（如 ws://127.0.0.1:9222/...），不支持其他协议',
  non_loopback_ws: '安全策略仅允许连接本机回环地址（127.0.0.1 / localhost / [::1]）',
  invalid_ports: '扫描端口参数无效，请输入 1..65535 范围内的合法端口号',
  invalid_port: '调试端口号超出有效范围（1024..65535）',
  invalid_section: '请求的实时检查区块不受支持',
  invalid_kind: '请求的图鉴或数据类别不受支持',
  invalid_jct_params: '生成 .jct.json 预设包的参数无效',
  rpg_studio_stopped: 'RPG Studio 后端会话已停止，请重新启动工作台服务',
  unknown_field: '请求包含后端未识别的字段，请刷新页面确保前后端版本一致',
  game_dir_required: '请先选择或打开一个游戏目录，再执行存档自动备份操作',
  invalid_policy: '自动备份策略参数无效（间隔 1..300 秒、份数 1..200、容量 8..2048 MB）',
  unsafe_path: '目标路径被安全策略拦截（禁止网络 UNC 路径与设备路径）',
  symlink_not_allowed: '检测到符号链接或目录联接（symlink/junction），安全策略已拒绝访问',
  invalid_backup_root: '自动备份根目录位置不合法（必须位于游戏目录之外）',
  unsupported_game_dir: '该目录不是受支持的 VX Ace / MV / MZ 游戏目录，无法启用自动备份',
  snapshot_not_found: '指定的自动备份快照不存在或已被轮换清理，请点击刷新列表',
  invalid_snapshot_id: '自动备份快照 ID 格式无效，已拒绝恢复',
  corrupt_snapshot: '自动备份快照清单或数据文件不完整，已拒绝恢复以保护原存档',
  sha256_mismatch: '自动备份快照 SHA-256 校验未通过（文件可能已损坏），已拒绝恢复',
  invalid_marshal: 'VX Ace 快照未通过 Marshal 4.8 完整性校验，已拒绝恢复',
  engine_mismatch: '快照记录的游戏引擎与当前目录不匹配，已拒绝恢复',
  target_escapes_game_dir: '恢复目标路径越出当前游戏目录边界，已拒绝写入',
  invalid_restore_target: '目标存档路径状态异常（非普通文件或目录受阻），无法恢复',
  save_too_large: '单个存档文件超过 64 MiB 安全上限，已跳过自动备份',
  invalid_save_name: '存档文件名筛选条件不合法，请检查后重试',
  invalid_limit: '列表数量上限参数不合法，请刷新页面后重试',
  invalid_reason: '快照触发标签参数不合法',
  auto_backup_config_load_failed: '自动备份配置文件读取失败，已暂停写盘以保护原配置，请检查 rpg_auto_backup.json',
  auto_backup_config_persist_failed: '自动备份配置文件写入失败，请检查磁盘空间与写入权限',
  game_not_configured: '该游戏尚未配置自动备份策略',
  watcher_stopped: '自动备份守护线程已停止，请重新打开工作台',
  path_escape: '目标路径越出允许的目录安全边界，操作已拒绝',
  scan_failed: '扫描存档目录失败，请检查文件权限后重试',
  save_backup_error: '存档自动备份操作失败，请检查目录状态与权限后重试',
  vxace_not_open: '尚未打开 VX Ace 游戏目录，无法探测实时进程',
  vxace_process_not_found: '未检测到运行中的 VX Ace (Game.exe) 进程，请先启动游戏或手动输入地图坐标',
  multiple_vxace_processes: '检测到多个运行中的 VX Ace 进程，请关闭多余窗口或改用 CLI --pid 指定',
  vxace_live_unavailable: 'VX Ace 实时进程探针暂不可用（请确认游戏正在运行且当前环境支持只读进程探测）',
  invalid_pid: '进程 PID 格式无效（必须是正整数）',
  invalid_include_route: '路线计算开关参数无效',
  invalid_goal: '目标坐标或事件参数无效（需为非负整数坐标或正整数事件 ID，且不可同时指定）',
  invalid_map_id: '地图 ID 无效（需为 1..9999 范围内的正整数）',
  invalid_coord: '地图坐标无效（X 与 Y 均须为 0..9999 范围内的非负整数）',
  invalid_max_routes: '最大路线条数参数无效（范围 0..64）',
  event_not_found: '在当前地图中未找到指定事件 ID',
  invalid_depth: '侦察多跳深度无效（范围 0..3）',
  invalid_max_maps: '最大侦察地图数无效（范围 1..24）',
  invalid_include_live: '活进程检测开关参数无效',
  invalid_max_changes: '最大差异条数参数无效（范围 1..2000）',
  vxace_doctor_error: 'VX Ace 运行体检执行失败，请检查游戏目录完整性后重试',
  VxAceDoctorError: 'VX Ace 运行体检执行失败，请检查游戏目录完整性后重试',
  invalid_pe: '主程序 PE 文件头格式异常，无法解析 4GB LAA 标志',
  file_too_large: '目标文件超过安全体积上限，已拒绝读取',
  file_not_found: '找不到指定的游戏目录或存档文件，请检查路径后重试',
  process_probe_error: '采集活进程体检指标失败，可取消勾选活进程检测后再试',
  invalid_argument: '请求参数格式或取值范围不合法，请检查后重试',
  invalid_path: '路径格式无效，请检查后重试',
});

function extractErrorCode(err) {
  const direct = String(err?.code || err?.error || '').trim();
  if (direct && Object.prototype.hasOwnProperty.call(BACKEND_ERROR_ZH, direct)) {
    return direct;
  }
  const msg = String(err?.message || '').trim();
  if (msg && Object.prototype.hasOwnProperty.call(BACKEND_ERROR_ZH, msg)) {
    return msg;
  }
  return direct || msg;
}

function formatBackendError(err) {
  const code = extractErrorCode(err);
  if (code && Object.prototype.hasOwnProperty.call(BACKEND_ERROR_ZH, code)) {
    return BACKEND_ERROR_ZH[code];
  }
  const raw = String(err?.message || err || '').trim();
  return raw || '操作失败，请稍后重试';
}

function isMvInspectNotReadyError(err) {
  return extractErrorCode(err) === 'mvmz_inspect_failed';
}

export const RPG_API = Object.freeze({
  STATUS: '/api/rpg/status',
  VXACE_OPEN: '/api/rpg/vxace/open',
  VXACE_DATABASE: '/api/rpg/vxace/database',
  VXACE_SAVE: '/api/rpg/vxace/save',
  VXACE_SWITCHES: '/api/rpg/vxace/switches',
  VXACE_VARIABLES: '/api/rpg/vxace/variables',
  VXACE_DIFF: '/api/rpg/vxace/diff',
  VXACE_MUTATE: '/api/rpg/vxace/mutate',
  VXACE_WASH_NAMES: '/api/rpg/vxace/wash_names',
  VXACE_SOUNDS: '/api/rpg/vxace/sounds',
  MVMZ_CONNECT: '/api/rpg/mvmz/connect',
  MVMZ_INSPECT: '/api/rpg/mvmz/inspect',
  MVMZ_MUTATE: '/api/rpg/mvmz/mutate',
  MVMZ_JCT: '/api/rpg/mvmz/jct',
});

const MAIN_TABS = Object.freeze([
  ['quick', '⚡ 快捷修改'],
  ['inventory', '🎒 物品装备'],
  ['actors', '👥 角色队伍'],
  ['map_diff', '🗺️ 地图与对比'],
  ['advanced', '⚙️ 高级与开关'],
]);

function ensureStylesheet() {
  if (typeof document === 'undefined' || typeof document.getElementById !== 'function') return;
  if (document.getElementById(CSS_LINK_ID)) return;
  const link = document.createElement('link');
  link.id = CSS_LINK_ID;
  link.rel = 'stylesheet';
  link.href = CSS_HREF;
  if (document.head && typeof document.head.append === 'function') {
    document.head.append(link);
  }
}

function createVectorIcon(pathD) {
  if (typeof document === 'undefined' || typeof document.createElementNS !== 'function') return null;
  const tpl = typeof document.getElementById === 'function' ? document.getElementById('nav-icons') : null;
  const ns = tpl?.content?.firstElementChild?.namespaceURI
    || (typeof document.querySelector === 'function' ? document.querySelector('.jz-nav-icon svg')?.namespaceURI : '')
    || '';
  if (!ns) return null;
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  const path = document.createElementNS(ns, 'path');
  path.setAttribute('d', pathD);
  svg.append(path);
  return svg;
}

function fmtCountdown(sec) {
  const s = Math.max(0, Math.ceil(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
}

function extractPortFromWsUrl(wsUrl) {
  const m = String(wsUrl || '').match(/:(\d+)(?:\/|$)/);
  return m ? Number(m[1]) : null;
}

function cleanUserPathInput(rawDir) {
  let text = String(rawDir || '').trim();
  while (
    text.length >= 2
    && text[0] === text[text.length - 1]
    && (text[0] === '"' || text[0] === "'")
  ) {
    text = text.slice(1, -1).trim();
  }
  return text;
}

function mountPanel(ctx, container) {
  ensureStylesheet();
  container.classList?.add('jz-rpg');

  const isReadOnly = Boolean(ctx.manifest?.read_only || ctx.manifest?.auth_role === 'read_only');
  const controller = new AbortController();
  const unsubs = [];

  let disposed = false;
  let gen = 0;
  let jctGen = 0;
  let vxWorkspaceGen = 0;
  let vxSaveGen = 0;
  let mvSessionGen = 0;
  let launchPollGen = 0;
  let launchPollTimer = null;
  let statusInitialized = false;
  const pendingObjectUrls = new Map();

  let activeMode = 'vxace';
  let activeTab = 'quick';
  let dryRunMode = false;
  let pluginVersion = '0.1.0';

  let armToken = '';
  let armUntil = 0;
  let armSource = '';
  let armTimer = null;
  let undoPaths = [];
  let lastUndoLabel = '';

  const vxState = {
    loaded: false,
    gameDir: '',
    gameTitle: '',
    saveInRoot: false,
    hasDataEx: false,
    dataExBytes: null,
    saves: [],
    opening: false,
    loadingSave: false,
    selectedSave: '',
    saveData: null,
    backups: [],
    originalSoundNames: new Map(),
  };

  const mvState = {
    connected: false,
    gameDir: '',
    engine: '',
    engineVersion: '',
    title: '',
    wsUrl: '',
    port: null,
    overview: null,
    lastJct: null,
  };
  let libraryItemsCache = [];

  function hasRoute(method, path) {
    const routes = ctx.manifest?.api_routes;
    if (!Array.isArray(routes)) return false;
    const upper = method.toUpperCase();
    return routes.some(r => String(r?.method || '').toUpperCase() === upper && r?.path === path);
  }

  function isArmed() {
    return !isReadOnly && Boolean(armToken) && Date.now() < armUntil;
  }

  function clearArm() {
    armToken = '';
    armUntil = 0;
    armSource = '';
    updateLockUI();
  }

  function clearLaunchPoll() {
    launchPollGen += 1;
    if (launchPollTimer !== null) {
      clearTimeout(launchPollTimer);
      launchPollTimer = null;
    }
  }

  function clearPendingObjectUrls() {
    for (const [handle, url] of pendingObjectUrls.entries()) {
      clearTimeout(handle);
      try {
        URL.revokeObjectURL(url);
      } catch {
        // 清理阶段容错
      }
    }
    pendingObjectUrls.clear();
  }

  function buildUrl(path, params) {
    if (!params) return path;
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== '') qs.set(k, String(v));
    }
    const query = qs.toString();
    return query ? `${path}?${query}` : path;
  }

  async function apiGet(path, params) {
    return ctx.api(buildUrl(path, params), {
      method: 'GET',
      signal: controller.signal,
    });
  }

  async function apiPostRead(path, body) {
    return ctx.api(path, {
      method: 'POST',
      signal: controller.signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  }

  async function apiPostAdmin(path, body) {
    if (isReadOnly) {
      throw new Error('当前为只读令牌，修改功能已锁定');
    }
    return ctx.api(path, {
      method: 'POST',
      signal: controller.signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  }

  async function maybeRenewArmBeforeWrite() {
    if (armSource !== 'rpg' || !isArmed()) return;
    if (armUntil - Date.now() > AUTO_RENEW_THRESHOLD_MS) return;
    if (!hasRoute('POST', RPG_EXTRA_API.ARM)) return;
    try {
      const res = await apiPostRead(RPG_EXTRA_API.ARM, { scope: 'all', ttl_sec: HUMAN_ARM_TTL_SEC });
      if (disposed) return;
      if (res && res.arm_token) {
        armToken = String(res.arm_token);
        armUntil = Date.now() + Number(res.expires_in || HUMAN_ARM_TTL_SEC) * 1000;
        updateLockUI();
      }
    } catch {
      // 续期失败时继续使用现有尚未过期令牌
    }
  }

  async function apiPostWrite(path, body, dryRun, check) {
    if (isReadOnly) {
      throw new Error('当前为只读令牌，修改功能已锁定');
    }
    if (!isArmed()) {
      const actionLabel = dryRun ? '干跑预演' : '修改操作';
      throw new Error(`当前处于 🔒 只读保护，执行${actionLabel}前请先点击顶栏「解锁修改」`);
    }
    await maybeRenewArmBeforeWrite();
    check?.();
    const headers = {
      'Content-Type': 'application/json',
      'X-Jizai-Arm': armToken,
    };
    return ctx.api(path, {
      method: 'POST',
      signal: controller.signal,
      headers,
      body: JSON.stringify(body),
    });
  }

  // ------------------------------------------------------------------
  // 1. 顶栏：品牌标题 + 引擎状态 + 一键安全锁（🔒 只读保护 ⇄ 🔓 允许修改）
  // ------------------------------------------------------------------

  const topbar = el('header', '', 'jz-rpg-topbar');
  const brand = el('div', '', 'jz-rpg-topbar-brand');
  const brandMark = el('span', '', 'jz-rpg-brand-mark');
  brandMark.setAttribute('aria-hidden', 'true');
  const brandSvg = createVectorIcon(RPG_ICON_PATH);
  if (brandSvg) brandMark.append(brandSvg);
  else brandMark.textContent = '✦';
  brand.append(brandMark, el('h1', 'RPG Studio', 'jz-rpg-topbar-title'));
  const statusPill = el('span', '加载中…', 'jz-rpg-engine-badge');
  const dryRunPill = el('span', '仅预演模式', 'jz-badge jz-rpg-badge-warn');
  dryRunPill.hidden = true;
  brand.append(statusPill, dryRunPill);

  const controls = el('div', '', 'jz-rpg-topbar-controls');
  let lockBtn = null;
  if (isReadOnly) {
    lockBtn = makeButton(controls, '🔒 只读令牌（仅查看）', null, 'jz-rpg-lock-btn is-readonly');
    lockBtn.disabled = true;
  } else {
    lockBtn = makeButton(controls, '🔒 只读保护 · 点击解锁修改', () => runTask(toggleLock), 'jz-rpg-lock-btn');
    lockBtn.setAttribute('aria-pressed', 'false');
  }
  const btnRefresh = makeButton(controls, '刷新', () => runTask(refreshAll));
  topbar.append(brand, controls);

  function updateStatusPill() {
    const parts = [`v${pluginVersion}`];
    if (vxState.loaded) {
      const t = vxState.gameTitle || 'VX Ace';
      parts.push(`VX Ace: ${t}`);
    }
    if (mvState.connected) {
      const eng = mvState.engine || 'MV/MZ';
      parts.push(`${eng} 实时已连`);
    }
    if (!vxState.loaded && !mvState.connected) {
      parts.push('等待打开游戏');
    }
    statusPill.textContent = parts.join(' · ');
  }

  function updateLockUI() {
    if (disposed || isReadOnly || !lockBtn) return;
    const remainSec = Math.max(0, Math.ceil((armUntil - Date.now()) / 1000));
    if (armToken && remainSec > 0) {
      lockBtn.textContent = `🔓 允许修改 · ${fmtCountdown(remainSec)}`;
      lockBtn.classList.add('is-unlocked');
      lockBtn.setAttribute('aria-pressed', 'true');
      lockBtn.title = '当前允许修改游戏数据；点击可随时切回只读保护';
    } else {
      armToken = '';
      armUntil = 0;
      armSource = '';
      lockBtn.textContent = '🔒 只读保护 · 点击解锁修改';
      lockBtn.classList.remove('is-unlocked');
      lockBtn.setAttribute('aria-pressed', 'false');
      lockBtn.title = '开启 15 分钟安全修改会话（所有写入自动留底备份）';
    }
  }

  async function doArm() {
    if (isReadOnly) return;
    const manual = manualArmInput ? manualArmInput.value.trim() : '';
    if (manual) {
      armToken = manual;
      armUntil = Date.now() + HUMAN_ARM_TTL_SEC * 1000;
      armSource = 'manual';
      manualArmInput.value = '';
      updateLockUI();
      setNotice('已启用手动内存修改令牌（15 分钟，离开页面自动清除）');
      return;
    }
    if (hasRoute('POST', RPG_EXTRA_API.ARM)) {
      const res = await apiPostRead(RPG_EXTRA_API.ARM, { scope: 'all', ttl_sec: HUMAN_ARM_TTL_SEC });
      if (disposed) return;
      armToken = String(res.arm_token || res.token || '1');
      const ttl = Number(res.expires_in || HUMAN_ARM_TTL_SEC);
      armUntil = Date.now() + ttl * 1000;
      armSource = 'rpg';
      updateLockUI();
      setNotice(`已解锁修改权限（${Math.round(ttl / 60) || 1} 分钟有效，所有写盘自动备份到 _versions/）`);
      return;
    }
    const selectedTarget = typeof ctx.target?.get === 'function' ? ctx.target.get() : '';
    if (selectedTarget && hasRoute('POST', '/api/trainer/write/arm')) {
      const res = await apiPostRead('/api/trainer/write/arm', { target: selectedTarget });
      if (disposed) return;
      armToken = String(res.arm_token || res.token || '');
      armUntil = Date.now() + Number(res.expires_in || 60) * 1000;
      armSource = 'trainer';
      updateLockUI();
      setNotice(`已复用目标 ${selectedTarget} 的修改授权`);
      return;
    }
    armToken = '1';
    armUntil = Date.now() + 60_000;
    armSource = 'header';
    updateLockUI();
    setNotice('已开启前端修改开关；若后端需要专用令牌，请展开底部「开发者 / 高级细节」填入');
  }

  async function doDisarm() {
    const prevSource = armSource;
    clearArm();
    try {
      if (prevSource === 'rpg' && hasRoute('POST', RPG_EXTRA_API.DISARM)) {
        await apiPostRead(RPG_EXTRA_API.DISARM, {});
      } else if (prevSource === 'trainer' && hasRoute('POST', '/api/trainer/write/disarm')) {
        const selectedTarget = typeof ctx.target?.get === 'function' ? ctx.target.get() : '';
        await apiPostRead('/api/trainer/write/disarm', selectedTarget ? { target: selectedTarget } : {});
      }
    } catch {
      // 本地令牌已立即销毁
    }
    setNotice('已切回 🔒 只读保护模式');
  }

  async function toggleLock() {
    if (isArmed()) {
      await doDisarm();
    } else {
      await doArm();
    }
  }

  // ------------------------------------------------------------------
  // 2. 消息提示条（含一键撤销按钮）与错误栏
  // ------------------------------------------------------------------

  const alertBox = el('p', '', 'jz-rpg-alert');
  alertBox.setAttribute('role', 'alert');

  const toastBar = el('div', '', 'jz-rpg-toast');
  toastBar.setAttribute('role', 'status');
  toastBar.hidden = true;
  const toastMsg = el('span', '', 'jz-rpg-toast-msg');
  const toastActions = el('div', '', 'jz-rpg-toast-actions');
  const btnToastUndo = makeButton(
    toastActions,
    '↩️ 撤销刚才修改',
    () => runTask(() => restoreVxBackup(undoPaths)),
    'jz-rpg-undo-btn',
  );
  btnToastUndo.hidden = true;
  const btnToastClose = makeButton(toastActions, '关闭', () => {
    toastBar.hidden = true;
  });
  toastBar.append(toastMsg, toastActions);

  function clearUndoState() {
    undoPaths = [];
    lastUndoLabel = '';
    btnToastUndo.hidden = true;
  }

  let libraryWarning = '';
  let taskError = '';

  function setError(msg) {
    if (disposed) return;
    taskError = msg || '';
    alertBox.textContent = [...new Set([taskError, libraryWarning].filter(Boolean))].join(' · ');
  }

  function setNotice(msg, opts = {}) {
    if (disposed) return;
    if (!msg) {
      toastBar.hidden = true;
      toastMsg.textContent = '';
      btnToastUndo.hidden = true;
      return;
    }
    toastBar.hidden = false;
    toastMsg.textContent = String(msg);
    const paths = opts.undoPaths || [opts.undoBackupRelPath].filter(Boolean);
    if (paths.length && !isReadOnly) {
      undoPaths = paths;
      lastUndoLabel = String(opts.undoLabel || '刚才修改');
      btnToastUndo.textContent = `↩️ 撤销${lastUndoLabel}`;
      quickPanel.render();
      btnToastUndo.hidden = false;
    } else {
      btnToastUndo.hidden = true;
    }
  }

  // ------------------------------------------------------------------
  // 3. 底部折叠「开发者 / 高级细节」抽屉（dry_run / 手动令牌 / 原始回执）
  // ------------------------------------------------------------------

  const devDrawer = el('details', '', 'jz-rpg-dev-drawer');
  const devSummary = el('summary', '🔧 开发者 / 高级细节（干跑预演模式 · 手动布防令牌 · 最近原始 JSON 回执）');
  const devBody = el('div', '', 'jz-rpg-dev-body');

  let dryRunChk = null;
  let manualArmInput = null;
  if (!isReadOnly) {
    const devOptsRow = el('div', '', 'jz-rpg-form-grid');
    dryRunChk = makeField(devOptsRow, '仅干跑预演模式（点击修改按钮只模拟对比，绝不写盘/改内存）', {
      type: 'checkbox',
      value: false,
    });
    dryRunChk.onchange = () => {
      dryRunMode = Boolean(dryRunChk.checked);
      dryRunPill.hidden = !dryRunMode;
      renderAllViews();
      setNotice(dryRunMode ? '已开启仅干跑预演模式：修改操作只展示预计差异，不实际落盘' : '已退出干跑预演模式：修改操作将直接生效');
    };
    devBody.append(devOptsRow);

    const armManualRow = el('div', '', 'jz-rpg-form-grid');
    manualArmInput = makeField(armManualRow, '手动填入外部 X-Jizai-Arm 令牌（仅驻留内存）', {
      type: 'password',
      placeholder: '留空自动使用顶栏解锁按钮',
      labelClass: 'jz-rpg-grow',
      inputClass: 'jz-rpg-input-wide',
    });
    makeButton(armManualRow, '应用内存令牌', () => {
      const val = manualArmInput.value.trim();
      if (!val) {
        setError('请先输入有效的 X-Jizai-Arm 令牌');
        return;
      }
      armToken = val;
      armUntil = Date.now() + HUMAN_ARM_TTL_SEC * 1000;
      armSource = 'manual';
      manualArmInput.value = '';
      updateLockUI();
      setNotice('已应用内存 X-Jizai-Arm 令牌');
    });
    devBody.append(armManualRow);
  }

  const receiptCard = el('div', '', 'jz-stack jz-rpg-receipt');
  const receiptHead = el('div', '', 'jz-rpg-section-head');
  const receiptTitle = el('h3', '最近操作回执');
  const receiptBadge = el('span', '暂无写操作记录', 'jz-badge');
  receiptHead.append(receiptTitle, receiptBadge);
  const receiptTableHost = el('div', '', 'jz-stack');
  const receiptJsonDetails = el('details');
  receiptJsonDetails.append(el('summary', '查看完整原始 JSON 响应'));
  const receiptPre = el('pre');
  receiptJsonDetails.append(receiptPre);
  receiptCard.append(receiptHead, receiptTableHost, receiptJsonDetails);
  devBody.append(receiptCard);
  devDrawer.append(devSummary, devBody);

  function showReceipt(title, result, dryRun) {
    if (disposed) return;
    receiptTitle.textContent = `${title} · ${dryRun ? '干跑预演' : '已生效回执'}`;
    const backupText = result?.backup_rel_path || result?.backup_path || '';
    const backupTag = backupText ? ` · 已留底` : '';
    const count = Array.isArray(result?.changes)
      ? result.changes.length
      : Array.isArray(result?.applied) && result.applied.length
        ? result.applied.length
        : Array.isArray(result?.planned)
          ? result.planned.length
          : (result?.patch_count ?? result?.count ?? (result?.restored ? 1 : 0));

    if (dryRun) {
      receiptBadge.textContent = `干跑预演（未落盘）· 预计变更 ${count} 项`;
      receiptBadge.className = 'jz-badge';
    } else if (result?.changed === false) {
      receiptBadge.textContent = '无变更（未改写文件）';
      receiptBadge.className = 'jz-badge';
    } else {
      receiptBadge.textContent = `执行完成 · 变更 ${count} 项${backupTag}`;
      receiptBadge.className = 'jz-badge jz-rpg-badge-armed';
    }

    receiptTableHost.replaceChildren();
    const changes = Array.isArray(result?.changes) ? result.changes : [];
    const conflicts = Array.isArray(result?.conflicts) ? result.conflicts : [];
    const planned = Array.isArray(result?.planned) ? result.planned : [];
    const applied = Array.isArray(result?.applied) ? result.applied : [];

    if (changes.length > 0) {
      const { tbody } = makeTable(receiptTableHost, ['字段 / 项', '改前', '改后', '说明']);
      for (const ch of changes) {
        const tr = el('tr');
        const fieldText = ch.field || (ch.index !== undefined ? `音效 #${ch.index} ${ch.label || ''}` : '—');
        tr.append(
          el('td', fieldText, 'jz-rpg-mono'),
          el('td', fmtVal(ch.before), 'jz-rpg-mono'),
          el('td', fmtVal(ch.after), 'jz-rpg-mono'),
          el('td', ch.action || ch.container || (ch.field === 'name' ? 'SE 文件名' : '')),
        );
        tbody.append(tr);
      }
    } else if (applied.length > 0 || planned.length > 0) {
      const list = applied.length > 0 ? applied : planned;
      const { tbody } = makeTable(receiptTableHost, ['操作', '参数 / 结果']);
      for (const step of list) {
        const tr = el('tr');
        tr.append(
          el('td', String(step.op || 'mutate'), 'jz-rpg-mono'),
          el('td', JSON.stringify(step.result ?? step), 'jz-rpg-mono jz-rpg-wrap'),
        );
        tbody.append(tr);
      }
    } else {
      receiptTableHost.append(el('p', '本次操作无额外差异项。', 'jz-muted'));
    }

    if (conflicts.length > 0) {
      receiptTableHost.append(el('p', `检测到 ${conflicts.length} 处共享 LINK 冲突已安全跳过（详见下方 JSON）。`, 'jz-danger'));
    }

    const dx = result?.dataex_sync;
    if (dx && dx.detected) {
      if (dx.action === 'skipped_large_cache') {
        const mb = dx.size_bytes ? ` (${(dx.size_bytes / (1024 * 1024)).toFixed(1)} MiB)` : '';
        receiptTableHost.append(el('p', `检测到超大 DataEx.rvdata2 缓存${mb}，已跳过自动同步；如需强制同步可使用 CLI --sync-dataex。`, 'jz-muted'));
      } else if (dx.action === 'patched') {
        const verb = dryRun ? '预计同步补丁' : '已同步更新';
        receiptTableHost.append(el('p', `DataEx.rvdata2 缓存${verb}（${dx.patch_count ?? 0} 处补丁）。`, 'jz-muted'));
      }
    }

    receiptPre.textContent = JSON.stringify(result, null, 2);
    if (dryRun) {
      devDrawer.open = true;
    }
  }

  // ------------------------------------------------------------------
  // 4. 统一任务执行器（错误翻译与安全门禁拦截）
  // ------------------------------------------------------------------

  async function runTask(fn) {
    if (disposed) return;
    setError('');
    try {
      await fn();
    } catch (err) {
      if (disposed || err?.name === 'AbortError') return;
      const errCode = err?.code || err?.error || '';
      const errMsg = String(err?.message || '');
      if (
        errCode === 'not_armed'
        || errCode === 'arm_expired'
        || errCode === 'arm_scope_mismatch'
        || (err?.status === 409 && extractErrorCode(err) !== 'workspace_mismatch')
        || (err?.status === 403 && /(?:not_armed|arm_expired|arm_scope_mismatch)/.test(errMsg))
      ) {
        clearArm();
        setError('当前修改授权已锁定或过期，请点击顶栏「🔒 只读保护 · 点击解锁修改」后再试');
        return;
      }
      if (errCode === 'readonly_token') {
        setError('当前为只读令牌，后端已拒绝写入请求');
        return;
      }
      setError(formatBackendError(err));
    }
  }

  // ------------------------------------------------------------------
  // 5. 核心业务动作（游戏识别、库、VX Ace、MV/MZ 启动与连接、读写与撤销）
  // ------------------------------------------------------------------

  function requireVxSave() {
    if (!vxState.loaded) throw new Error('请先打开一个 VX Ace 游戏目录');
    const save = vxState.selectedSave;
    if (vxState.opening || vxState.loadingSave) throw new Error('正在切换游戏或存档，请等待读取完成');
    if (!save || vxState.saveData?.save_name !== save) throw new Error('请先读取有效存档');
    return save;
  }

  function normalizeSaves(rawSaves) {
    return (Array.isArray(rawSaves) ? rawSaves : []).map(item => (
      typeof item === 'string'
        ? { name: item, size: null, playtime_s: null, error: '' }
        : {
            name: String(item.name || ''),
            size: item.size,
            playtime_s: item.playtime_s,
            error: item.error ? String(item.error) : '',
          }
    )).filter(item => item.name);
  }

  function pickInitialSaveName(saves) {
    if (!Array.isArray(saves) || saves.length === 0) return '';
    const healthy = saves.find(item => item && item.name && !item.error);
    return healthy ? healthy.name : (saves[0]?.name || '');
  }

  async function refreshLibrary() {
    if (!hasRoute('GET', RPG_EXTRA_API.LIBRARY)) return;
    try {
      const res = await apiGet(RPG_EXTRA_API.LIBRARY);
      if (disposed) return;
      if (res.library_load_failed) {
        reportLibraryFailure(res);
        return;
      }
      if (libraryWarning === BACKEND_ERROR_ZH.library_load_failed) reportLibraryFailure({ library_load_failed: false });
      libraryItemsCache = Array.isArray(res?.items) ? res.items : [];
      if (mvState.connected && !mvState.gameDir && mvState.port) {
        const matched = libraryItemsCache.find(
          it => (it.engine === 'mv' || it.engine === 'mz') && Number(it.last_port) === Number(mvState.port),
        );
        if (matched?.game_dir) mvState.gameDir = String(matched.game_dir);
      }
      launcher.setLibrary(libraryItemsCache);
    } catch {
      // 游戏库读取失败不阻断主流程
    }
  }

  async function refreshVxBackups() {
    if (!vxState.loaded || !hasRoute('GET', RPG_EXTRA_API.VXACE_BACKUPS)) {
      vxState.backups = [];
      return [];
    }
    const dirSnap = vxState.gameDir;
    const stamp = vxWorkspaceGen;
    try {
      const res = await apiGet(RPG_EXTRA_API.VXACE_BACKUPS);
      if (disposed || stamp !== vxWorkspaceGen || vxState.gameDir !== dirSnap) return [];
      vxState.backups = Array.isArray(res?.items) ? res.items : [];
      launcher.syncState();
      return vxState.backups;
    } catch {
      return vxState.backups;
    }
  }

  async function removeLibraryItem(gameDir) {
    if (isReadOnly) throw new Error('只读模式不可移除游戏库条目');
    if (!hasRoute('POST', RPG_EXTRA_API.LIBRARY_REMOVE)) return;
    const dir = cleanUserPathInput(gameDir);
    if (!dir) return;
    const res = await apiPostRead(RPG_EXTRA_API.LIBRARY_REMOVE, { game_dir: dir });
    if (disposed) return;
    launcher.setLibrary(Array.isArray(res?.items) ? res.items : []);
    if (res.removed) reportLibraryFailure({ persisted: true });
    setNotice(res.removed ? '已从最近游戏库移除' : '游戏库中已无此条目');
  }

  function reportLibraryFailure(result) {
    if (result.library_load_failed) libraryWarning = BACKEND_ERROR_ZH.library_load_failed;
    else if (result.persisted === false) libraryWarning = '游戏库未能保存到磁盘，请检查磁盘空间与写入权限';
    else if (result.persisted === true || result.library_load_failed === false) libraryWarning = '';
    else return;
    setError(taskError);
  }

  async function changeGameDir(rawDir, detect) {
    const dir = cleanUserPathInput(rawDir);
    if (!dir) throw new Error('请先输入游戏根目录路径');
    const wsStamp = ++vxWorkspaceGen;
    gen++;
    vxSaveGen++;
    vxState.loadingSave = false;
    vxState.opening = true;
    launcher.setDirValue(dir);
    launcher.syncState();
    quickPanel.render();
    try {
      if (detect && hasRoute('POST', RPG_EXTRA_API.DETECT)) {
        await detectAndOpenDir(dir, wsStamp);
      } else {
        await openVxDir(dir, wsStamp);
      }
    } catch (err) {
      if (disposed || wsStamp !== vxWorkspaceGen) return;
      if (vxState.saveData) vxState.selectedSave = vxState.saveData.save_name;
      if (activeMode === 'vxace' && vxState.loaded) launcher.setDirValue(vxState.gameDir);
      throw err;
    } finally {
      if (!disposed && wsStamp === vxWorkspaceGen) {
        vxState.opening = false;
        renderAllViews();
      }
    }
  }

  async function detectAndOpenDir(dir, wsStamp) {
    const detected = await apiPostRead(RPG_EXTRA_API.DETECT, { game_dir: dir });
    if (disposed || wsStamp !== vxWorkspaceGen) return;
    reportLibraryFailure(detected);
    const resolvedDir = cleanUserPathInput(detected.game_dir) || dir;
    launcher.setDirValue(resolvedDir);
    if (detected.engine === 'vxace') {
      launcher.setDetected(null);
      await openVxDir(resolvedDir, wsStamp);
      return;
    }
    await refreshLibrary();
    if (disposed || wsStamp !== vxWorkspaceGen) return;
    if (detected.engine === 'mz' || detected.engine === 'mv') {
      mvState.gameDir = resolvedDir;
      launcher.setDetected(detected);
      switchMode('mvmz');
      setNotice(`已识别 ${detected.engine.toUpperCase()} 游戏《${detected.game_title || '未命名'}》：可一键启动游戏并自动连接，或扫描已运行窗口`);
      if (hasRoute('GET', RPG_EXTRA_API.MVMZ_SCAN)) {
        await scanMvMzPorts({ silentEmpty: true });
      }
      return;
    }
    launcher.setDetected(null);
    if (detected.engine === 'unknown' && detected.has_rgss3a) {
      throw new Error(
        '检测到 VX Ace 加密资源包（Game.rgss3a），但缺少未加密的 Data/ 目录；当前仅支持读取与修改未加密 Data/ 目录下的 .rvdata2 数据，请先解包出 Data/ 后再打开',
      );
    }
    throw new Error('未在该目录识别到 VX Ace (Data/System.rvdata2) 或 MV/MZ (data/System.json) 游戏结构');
  }

  async function openVxDir(dir, wsStamp) {
    const res = await apiPostRead(RPG_API.VXACE_OPEN, { game_dir: dir });
    if (disposed || wsStamp !== vxWorkspaceGen) return;

    reportLibraryFailure(res);
    const sum = res.summary && typeof res.summary === 'object' ? res.summary : res;
    clearUndoState();
    vxState.loaded = true;
    vxState.gameDir = String(sum.game_dir || dir);
    vxState.gameTitle = String(sum.game_title || '');
    vxState.saveInRoot = Boolean(sum.save_in_root);
    vxState.hasDataEx = Boolean(sum.has_dataex_cache);
    vxState.dataExBytes = sum.dataex_size_bytes ?? null;
    vxState.saves = normalizeSaves(sum.saves || res.saves || []);
    vxState.selectedSave = pickInitialSaveName(vxState.saves);
    vxState.saveData = null;
    vxState.backups = [];
    vxState.originalSoundNames.clear();

    launcher.setDirValue(vxState.gameDir);
    launcher.setDetected(null);
    resetAllSubViews();
    updateStatusPill();
    launcher.syncState();
    await refreshLibrary();
    if (disposed || wsStamp !== vxWorkspaceGen) return;

    let saveLoadErr = null;
    if (vxState.selectedSave) {
      try {
        await loadVxSave(vxState.selectedSave, { fromMutation: true });
      } catch (err) {
        saveLoadErr = err;
      }
    }
    if (disposed || wsStamp !== vxWorkspaceGen) return;
    await refreshVxBackups();
    if (disposed || wsStamp !== vxWorkspaceGen) return;
    switchMode('vxace', { forceEnter: true });

    if (saveLoadErr) {
      throw saveLoadErr;
    }
    if (!vxState.selectedSave) {
      setNotice(`已打开 VX Ace 游戏：${vxState.gameTitle || vxState.gameDir}（当前暂无存档，可先在游戏内保存或在「高级与开关」管理音效与备份）`);
    }
  }

  async function loadVxSave(saveName, { silent = false, fromMutation = false } = {}) {
    if (!vxState.loaded) throw new Error('请先打开 VX Ace 游戏目录');
    const clean = String(saveName || '').trim();
    if (!clean) throw new Error('请先选择一个存档槽');
    const wsStamp = vxWorkspaceGen;
    const saveStamp = ++vxSaveGen;
    const prevSave = vxState.selectedSave;
    vxState.loadingSave = true;
    if (prevSave !== clean) advancedView.clearSwVar();
    let res;
    try {
      res = await apiGet(RPG_API.VXACE_SAVE, { save: clean });
    } catch (err) {
      if (disposed || wsStamp !== vxWorkspaceGen || saveStamp !== vxSaveGen) return;
      launcher.syncState();
      throw err;
    } finally {
      if (wsStamp === vxWorkspaceGen && saveStamp === vxSaveGen) vxState.loadingSave = false;
    }
    if (disposed || wsStamp !== vxWorkspaceGen || saveStamp !== vxSaveGen) return;
    let payload = res;
    if (res && typeof res.save === 'object' && res.save !== null) {
      payload = res.save;
    } else if (res && typeof res.data === 'object' && res.data !== null) {
      payload = res.data;
    }
    if (payload?.save_name !== clean) {
      launcher.syncState();
      throw new Error('存档槽与读取结果不一致，请重新读取');
    }
    vxState.selectedSave = clean;
    vxState.saveData = payload;
    launcher.syncState();
    renderAllViews();
    if (!fromMutation) {
      await advancedView.syncExternalChange({
        swVar: true,
        resetPage: prevSave !== clean,
      });
    }
    if (!silent && wsStamp === vxWorkspaceGen && saveStamp === vxSaveGen) {
      setNotice(`已读取存档 ${clean}`);
    }
  }

  async function refreshVxSave() {
    const save = requireVxSave();
    await loadVxSave(save);
    await refreshVxBackups();
    await advancedView.syncExternalChange({ backups: true });
  }

  async function scanMvMzPorts({ silentEmpty = false } = {}) {
    if (!hasRoute('GET', RPG_EXTRA_API.MVMZ_SCAN)) {
      throw new Error('当前后端不支持自动扫描，请展开手动输入端口号连接');
    }
    const res = await apiGet(RPG_EXTRA_API.MVMZ_SCAN);
    if (disposed) return;
    const targets = Array.isArray(res?.targets) ? res.targets : [];
    launcher.setScanTargets(targets);
    if (targets.length > 0) {
      setNotice(`扫描到 ${targets.length} 个运行中的回环调试窗口，点击「一键连接」即可接管`);
    } else if (!silentEmpty) {
      setNotice('暂未扫描到开启调试端口的 MV/MZ 游戏窗口；可粘贴游戏目录一键带调试端口启动');
    }
  }

  async function connectMvMz(payload, { fromPoll = false } = {}) {
    if (!fromPoll) {
      clearLaunchPoll();
    }
    const stamp = ++mvSessionGen;
    const res = await apiPostRead(RPG_API.MVMZ_CONNECT, payload);
    if (disposed || stamp !== mvSessionGen) return { connected: false, overviewReady: false };

    const info = res.engine_info || res.detect || res;
    mvState.connected = true;
    mvState.engine = String(info.engine || info.rpgmaker_name || 'MV/MZ');
    mvState.engineVersion = String(info.rpgmaker_version || info.engine_version || '');
    mvState.title = String(info.game_title || info.title || '');
    mvState.wsUrl = String(res.ws_url || payload?.ws_url || '');
    mvState.port = payload?.port || extractPortFromWsUrl(mvState.wsUrl);
    if (!mvState.gameDir && mvState.port && libraryItemsCache.length > 0) {
      const matched = libraryItemsCache.find(
        it => (it.engine === 'mv' || it.engine === 'mz') && Number(it.last_port) === Number(mvState.port),
      );
      if (matched?.game_dir) mvState.gameDir = String(matched.game_dir);
    }
    mvState.overview = null;

    launcher.setDetected(null);
    launcher.setScanTargets([]);
    resetAllSubViews();
    updateStatusPill();
    launcher.syncState();

    try {
      await refreshMvOverview({ notifyTabEnter: false });
    } catch (err) {
      if (disposed || stamp !== mvSessionGen) return { connected: false, overviewReady: false };
      if (isMvInspectNotReadyError(err)) {
        switchMode('mvmz', { skipAutoOverview: true, skipTabEnter: true });
        setNotice('已连上游戏窗口，请进入局内或读档后点击刷新');
        return { connected: true, overviewReady: false };
      }
      throw err;
    }

    if (disposed || stamp !== mvSessionGen) return { connected: false, overviewReady: false };
    switchMode('mvmz', { forceEnter: true });
    setNotice(`已连接实时游戏：${mvState.title || mvState.engine}`);
    return { connected: true, overviewReady: true };
  }

  async function launchMvMz(gameDir, exeName, port) {
    if (!hasRoute('POST', RPG_EXTRA_API.MVMZ_LAUNCH)) {
      throw new Error('当前后端未启用一键启动接口');
    }
    const dir = cleanUserPathInput(gameDir);
    if (!dir) throw new Error('请先输入 MV/MZ 游戏根目录路径');
    const dryRun = dryRunMode;
    const body = { game_dir: dir, dry_run: dryRun };
    if (exeName) body.exe_name = exeName;
    if (port) body.port = port;

    if (!dryRun) clearLaunchPoll();
    const pollId = launchPollGen;
    const res = await apiPostWrite(RPG_EXTRA_API.MVMZ_LAUNCH, body, dryRun);
    if (disposed || pollId !== launchPollGen) return;
    reportLibraryFailure(res);
    mvState.gameDir = String(res?.game_dir || dir);
    showReceipt('启动 MV/MZ 调试会话', res, dryRun);
    if (dryRun) {
      setNotice(`干跑预演：计划使用端口 ${res.port} 启动 ${res.exe_name}`);
      return;
    }

    await refreshLibrary();
    if (disposed || pollId !== launchPollGen) return;
    const chosenPort = Number(res.port);
    const autoWatchHint = res.auto_backup_watching ? '（存档自动备份守护已自动激活）' : '';
    setNotice(`已启动 ${res.exe_name}（端口 ${chosenPort}）${autoWatchHint}，正在等待游戏画面加载并自动连接…`);

    // 轮询自动接管连接（最多 12 次，每次间隔 850ms；与 mvSessionGen 解耦，卸载或手动连接时立即回收）
    let attempts = 0;
    let connectedOnce = false;
    const tryAutoConnect = async () => {
      if (disposed || pollId !== launchPollGen) return;
      launchPollTimer = null;
      attempts += 1;
      try {
        if (!connectedOnce || !mvState.connected) {
          const outcome = await connectMvMz({ port: chosenPort }, { fromPoll: true });
          if (disposed || pollId !== launchPollGen) return;
          if (outcome?.overviewReady) {
            return;
          }
          if (outcome?.connected) {
            connectedOnce = true;
            setNotice('已连上游戏窗口，请进入局内或读档后点击刷新');
          }
        } else {
          await refreshMvOverview({ notifyTabEnter: false });
          if (disposed || pollId !== launchPollGen) return;
          if (mvState.overview) {
            switchMode('mvmz', { forceEnter: true });
            setNotice(`已连接实时游戏：${mvState.title || mvState.engine}`);
            return;
          }
        }
      } catch (err) {
        if (disposed || pollId !== launchPollGen) return;
        if (connectedOnce && !isMvInspectNotReadyError(err)) {
          connectedOnce = false;
        }
      }
      if (disposed || pollId !== launchPollGen) return;
      if (attempts < 12) {
        launchPollTimer = setTimeout(() => {
          tryAutoConnect();
        }, 850);
      } else if (connectedOnce && mvState.connected) {
        setNotice('已连上游戏窗口，请进入局内或读档后点击刷新');
      } else {
        setNotice(`游戏已启动（端口 ${chosenPort}），请进入游戏主界面后点击上方「扫描运行中 MV/MZ」或输入端口 ${chosenPort} 连接`);
      }
    };
    launchPollTimer = setTimeout(() => {
      tryAutoConnect();
    }, 900);
  }

  async function refreshMvOverview({ notifyTabEnter = true } = {}) {
    if (!mvState.connected) return;
    const hadOverview = Boolean(mvState.overview);
    const sessStamp = mvSessionGen;
    const res = await apiGet(RPG_API.MVMZ_INSPECT, { section: 'overview' });
    if (disposed || sessStamp !== mvSessionGen) return;
    mvState.overview = res?.overview && typeof res.overview === 'object' ? res.overview : res;
    launcher.syncState();
    renderAllViews();
    if (notifyTabEnter && !hadOverview && activeMode === 'mvmz') {
      const currentView = viewMap.get(activeTab);
      if (currentView && typeof currentView.onTabEnter === 'function') {
        currentView.onTabEnter();
      }
    }
  }

  function beginVxWrite() {
    if (!vxState.loaded) throw new Error('请先打开 VX Ace 游戏目录');
    if (vxState.opening || vxState.loadingSave) throw new Error('正在切换游戏或存档，请等待读取完成');
    const stamp = vxWorkspaceGen;
    const gameDir = vxState.gameDir;
    const saveGen = vxSaveGen;
    function check() {
      if (disposed || stamp !== vxWorkspaceGen || gameDir !== vxState.gameDir) {
        throw new DOMException('工作区已切换', 'AbortError');
      }
    }
    async function post(path, body, dryRun) {
      try {
        return await apiPostWrite(path, { ...body, expected_game_dir: gameDir }, dryRun, () => {
          check();
          if (vxState.opening || vxState.loadingSave || saveGen !== vxSaveGen) throw new Error('存档已切换，请确认后重试');
        });
      } finally {
        check();
      }
    }
    async function refresh({ save, sounds = false, swVar = false } = {}) {
      check();
      if (save && saveGen === vxSaveGen && save === vxState.selectedSave) {
        await loadVxSave(save, { silent: true, fromMutation: true });
        check();
      }
      await refreshVxBackups();
      check();
      renderAllViews();
      await advancedView.syncExternalChange({ backups: true, sounds, swVar });
      check();
    }
    return { post, refresh, check };
  }

  async function mutateVx(operations, label, dryRunOverride) {
    const save = requireVxSave();
    const dryRun = dryRunOverride !== undefined ? Boolean(dryRunOverride) : dryRunMode;
    const write = beginVxWrite();
    const res = await write.post(RPG_API.VXACE_MUTATE, { save, operations, dry_run: dryRun }, dryRun);
    showReceipt(label || 'VX Ace 修改', res, dryRun);
    if (dryRun) {
      setNotice(`干跑预演完成：${label || 'VX Ace 修改'}（未落盘，详见底部回执）`);
    } else if (res?.changed === false) {
      setNotice(`${label || '操作'}未产生数据变化（未改写文件）`);
    } else {
      write.check();
      const backupRel = res?.backup_rel_path || '';
      setNotice(
        backupRel ? `${label || '修改'}已生效并自动留底` : `${label || '修改'}已生效`,
        {
          undoBackupRelPath: backupRel,
          undoLabel: label || '刚才修改',
        },
      );
      await write.refresh({ save });
    }
    return res;
  }

  async function washVxNames(dryRunOverride) {
    const save = requireVxSave();
    const dryRun = dryRunOverride !== undefined ? Boolean(dryRunOverride) : dryRunMode;
    const write = beginVxWrite();
    const res = await write.post(RPG_API.VXACE_WASH_NAMES, { save, dry_run: dryRun }, dryRun);
    showReceipt('一键洗中文名', res, dryRun);
    if (res.changed === false && res.conflicts?.length) {
      setNotice(`检测到 ${res.conflicts.length} 处共享引用冲突，已跳过洗名（未改写文件）`);
    } else if (dryRun) {
      setNotice(`干跑预演：预计更新 ${res.name_updates ?? 0} 个角色名、${res.nickname_updates ?? 0} 个称号`);
    } else if (res?.changed === false) {
      setNotice('存档角色名与称号已与数据库一致，无需修改（未改写文件）');
    } else {
      write.check();
      setNotice(`已同步 ${res.name_updates ?? 0} 个角色名与 ${res.nickname_updates ?? 0} 个称号`, {
        undoBackupRelPath: res?.backup_rel_path || '',
        undoLabel: '洗中文名',
      });
      await write.refresh({ save });
    }
    return res;
  }

  async function mutateVxSounds(updates, label, dryRunOverride) {
    if (!vxState.loaded) throw new Error('请先打开 VX Ace 游戏目录');
    const dryRun = dryRunOverride !== undefined ? Boolean(dryRunOverride) : dryRunMode;
    const write = beginVxWrite();
    const res = await write.post(RPG_API.VXACE_SOUNDS, { updates, dry_run: dryRun }, dryRun);
    showReceipt(label || '系统音效修改', res, dryRun);
    if (res.ok === false && !res.applied) throw new Error('DataEx.rvdata2 写入失败，音效未修改');
    if (dryRun) {
      setNotice(`干跑预演完成：${label || '系统音效修改'}（未落盘）`);
    } else if (res?.changed === false) {
      setNotice(`${label || '系统音效'}已是目标状态，未产生变化（未改写文件）`);
    } else {
      write.check();
      const message = res.partial
        ? '部分完成，已修改 System.rvdata2，但 DataEx.rvdata2 写入失败'
        : `${label || '系统音效'}已生效并自动留底`;
      setNotice(message, {
        undoPaths: res.backup_rel_paths || [res.backup_rel_path].filter(Boolean),
        undoLabel: '音效修改',
      });
      await write.refresh({ sounds: true });
    }
    return res;
  }

  async function restoreVxBackup(backupRelPath, dryRunOverride) {
    if (!vxState.loaded) throw new Error('请先打开 VX Ace 游戏目录');
    if (!hasRoute('POST', RPG_EXTRA_API.VXACE_RESTORE)) {
      throw new Error('当前后端不支持一键回滚接口');
    }
    const paths = Array.isArray(backupRelPath) ? backupRelPath : [backupRelPath].filter(Boolean);
    if (!paths.length) throw new Error('暂无可恢复的历史备份');
    const dryRun = dryRunOverride !== undefined ? Boolean(dryRunOverride) : dryRunMode;
    const write = beginVxWrite();
    const body = paths.length === 1 ? { backup_rel_path: paths[0] } : { backup_rel_paths: paths };
    const res = await write.post(RPG_EXTRA_API.VXACE_RESTORE, { ...body, dry_run: dryRun }, dryRun);
    write.check();
    const names = paths.map(path => path.split('/').pop()).join('、');
    showReceipt(`恢复备份 ${names}`, res, dryRun);
    if (dryRun) {
      setNotice(`干跑预演：将把 ${names} 恢复至历史版本`);
      return res;
    }
    if (res.ok === false) {
      const failed = res.failed_path.split('/').pop();
      const compensation = res.partial
        ? `补偿失败，请检查 ${res.rollback_failed_paths.join('、')} 和回执中的恢复前快照`
        : (res.rolled_back ? '已回滚此前替换的文件' : '尚未替换任何文件');
      setNotice(`${failed} 恢复失败，${compensation}`, { undoPaths: paths, undoLabel: lastUndoLabel || '音效修改' });
    } else {
      clearUndoState();
      setNotice(`已恢复 ${names}（恢复前原文件也已自动留底）`, {
        undoPaths: res.pre_restore_rel_paths || [res.pre_restore_rel_path].filter(Boolean),
        undoLabel: '此次恢复',
      });
    }
    const items = res.items || [res];
    const hasSave = items.some(item => item.scope === 'save');
    await write.refresh({
      save: hasSave ? vxState.selectedSave : '',
      swVar: hasSave,
      sounds: items.some(item => item.scope === 'data'),
    });
    return res;
  }

  function resolveRestoreTarget() {
    const latest = vxState.backups[0];
    const paths = undoPaths.length ? undoPaths : [latest?.backup_rel_path].filter(Boolean);
    if (!paths.length) return null;
    const names = paths.map(path => {
      const record = vxState.backups.find(item => item.backup_rel_path === path);
      const name = record?.target_name || path.split('/').pop();
      return record?.tag ? `${name} · ${record.tag}` : name;
    });
    const action = undoPaths.length ? `撤销「${lastUndoLabel}」` : '回滚';
    return { paths, label: `${action}：${names.join('、')}` };
  }

  async function mutateMv(operations, label, dryRunOverride) {
    if (!mvState.connected) throw new Error('请先连接运行中的 MV/MZ 游戏');
    const dryRun = dryRunOverride !== undefined ? Boolean(dryRunOverride) : dryRunMode;
    const res = await apiPostWrite(RPG_API.MVMZ_MUTATE, { operations, dry_run: dryRun }, dryRun);
    if (disposed) return res;
    showReceipt(label || 'MV/MZ 实时修改', res, dryRun);
    if (dryRun) {
      setNotice(`干跑预演完成：${label || '实时修改'}（未改动游戏内存）`);
    } else {
      if (res.partial) {
        setNotice(`部分完成，已执行 ${res.count} 项，失败步骤为 ${res.failed.op}，详见回执`);
        await refreshMvOverview();
        return res;
      }
      await refreshMvOverview();
      const clamped = (Array.isArray(res.applied) ? res.applied : [])
        .filter(step => step.op === 'set_item' && step.result?.clamped)
        .map(({ result }) => `${result.name || '#' + result.item_id} 实际数量 ${result.after}（已达上限）`);
      setNotice(clamped.length ? clamped.join('、') : `${label || '实时修改'}已生效`);
    }
    return res;
  }

  async function loadMvJct() {
    const stamp = ++jctGen;
    const res = await apiGet(RPG_API.MVMZ_JCT);
    if (disposed || stamp !== jctGen) return null;
    const bundle = res.bundle && typeof res.bundle === 'object' ? res.bundle : res;
    mvState.lastJct = bundle;
    setNotice('已生成 MV / MZ 便携 .jct.json 预设包');
    return bundle;
  }

  function downloadMvJct() {
    if (!mvState.lastJct) throw new Error('请先生成 .jct.json 预设包');
    const jsonText = JSON.stringify(mvState.lastJct, null, 2);
    if (typeof Blob === 'undefined' || typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') {
      throw new Error('当前环境不支持文件下载，请点击「复制 JSON」');
    }
    const blob = new Blob([jsonText], { type: 'application/json;charset=utf-8' });
    const objectUrl = URL.createObjectURL(blob);
    let clicked = false;
    try {
      const anchor = document.createElement('a');
      anchor.href = objectUrl;
      const appName = String(mvState.lastJct?.meta?.app_name || 'rpgmaker_mvmz').replace(/[^A-Za-z0-9._-]/g, '_');
      anchor.download = `${appName}.jct.json`;
      anchor.click();
      clicked = true;
    } finally {
      if (!clicked) {
        URL.revokeObjectURL(objectUrl);
      } else {
        const handle = setTimeout(() => {
          pendingObjectUrls.delete(handle);
          try {
            URL.revokeObjectURL(objectUrl);
          } catch {
            // 释放阶段容错
          }
        }, 1000);
        pendingObjectUrls.set(handle, objectUrl);
      }
    }
    setNotice('已触发 .jct.json 下载');
  }

  async function copyMvJct() {
    if (!mvState.lastJct) throw new Error('请先生成 .jct.json 预设包');
    if (typeof navigator === 'undefined' || !navigator.clipboard?.writeText) {
      throw new Error('当前环境不支持剪贴板 API，请从下方代码框复制');
    }
    await navigator.clipboard.writeText(JSON.stringify(mvState.lastJct, null, 2));
    setNotice('已复制 .jct.json 到剪贴板');
  }

  function hasAutoBackupSupport() {
    return hasRoute('GET', RPG_EXTRA_API.BACKUP_AUTO_STATUS);
  }

  function hasAutoBackupDiffSupport() {
    return hasRoute('GET', RPG_EXTRA_API.BACKUP_AUTO_DIFF);
  }

  function hasVxLiveSupport() {
    return hasRoute('GET', RPG_EXTRA_API.VXACE_LIVE);
  }

  function hasVxMapRoutesSupport() {
    return hasRoute('GET', RPG_EXTRA_API.VXACE_MAP_ROUTES);
  }

  function hasVxScoutSupport() {
    return hasRoute('GET', RPG_EXTRA_API.VXACE_SCOUT);
  }

  function hasVxRadarSupport() {
    return hasVxMapRoutesSupport() || hasVxScoutSupport();
  }

  function hasVxDoctorSupport() {
    return hasRoute('GET', RPG_EXTRA_API.VXACE_DOCTOR);
  }

  function getAutoBackupGameDir() {
    if (activeMode === 'vxace') {
      return vxState.loaded ? vxState.gameDir : '';
    }
    return mvState.gameDir || '';
  }

  async function fetchAutoBackupStatus(params = {}) {
    if (!hasAutoBackupSupport()) {
      throw new Error('当前后端未启用存档自动备份接口');
    }
    return apiGet(RPG_EXTRA_API.BACKUP_AUTO_STATUS, params);
  }

  async function fetchAutoBackupDiff(params = {}) {
    if (!hasAutoBackupDiffSupport()) {
      throw new Error('当前后端未启用自动备份快照对比接口');
    }
    return apiGet(RPG_EXTRA_API.BACKUP_AUTO_DIFF, params);
  }

  async function fetchVxLive(params = {}) {
    if (!hasVxLiveSupport()) {
      throw new Error('当前后端未启用 VX Ace 实时活体探针接口');
    }
    return apiGet(RPG_EXTRA_API.VXACE_LIVE, params);
  }

  async function fetchVxMapRoutes(params = {}) {
    if (!hasVxMapRoutesSupport()) {
      throw new Error('当前后端未启用 VX Ace 地图寻路接口');
    }
    return apiGet(RPG_EXTRA_API.VXACE_MAP_ROUTES, params);
  }

  async function fetchVxScout(params = {}) {
    if (!hasVxScoutSupport()) {
      throw new Error('当前后端未启用 VX Ace 事件侦察接口');
    }
    return apiGet(RPG_EXTRA_API.VXACE_SCOUT, params);
  }

  async function fetchVxDoctor(params = {}) {
    if (!hasVxDoctorSupport()) {
      throw new Error('当前后端未启用 VX Ace 运行体检接口');
    }
    return apiGet(RPG_EXTRA_API.VXACE_DOCTOR, params);
  }

  async function configureAutoBackup(body) {
    if (!hasRoute('POST', RPG_EXTRA_API.BACKUP_AUTO_CONFIG)) {
      throw new Error('当前后端未启用自动备份配置接口');
    }
    const res = await apiPostAdmin(RPG_EXTRA_API.BACKUP_AUTO_CONFIG, body);
    if (disposed) return res;
    showReceipt('存档自动备份配置', res, false);
    const enabled = Boolean(res?.policy?.enabled ?? res?.enabled);
    setNotice(
      enabled
        ? `已开启存档自动备份（每 ${res?.policy?.interval_sec ?? 5} 秒扫描，保留 ${res?.policy?.max_snapshots ?? 20} 份）`
        : '已保存自动备份策略（自动守护已关闭）',
    );
    return res;
  }

  async function runAutoBackupNow(body) {
    if (!hasRoute('POST', RPG_EXTRA_API.BACKUP_AUTO_RUN)) {
      throw new Error('当前后端未启用立即快照接口');
    }
    const res = await apiPostAdmin(RPG_EXTRA_API.BACKUP_AUTO_RUN, body);
    if (disposed) return res;
    showReceipt('立即存档快照', res, false);
    const created = Number(res?.created_count || 0);
    const skipped = Number(res?.skipped_unchanged || 0);
    setNotice(
      created > 0
        ? `已新增 ${created} 份自动备份快照（${skipped} 份未变化已跳过）`
        : `当前存档与最新快照一致，未重复写盘（已检查 ${skipped} 份）`,
    );
    return res;
  }

  async function restoreAutoBackup({ game_dir, snapshot_id, dry_run } = {}) {
    if (!hasRoute('POST', RPG_EXTRA_API.BACKUP_AUTO_RESTORE)) {
      throw new Error('当前后端未启用自动备份恢复接口');
    }
    const targetDir = cleanUserPathInput(game_dir || getAutoBackupGameDir());
    if (!targetDir) {
      throw new Error('请先选择或打开一个游戏目录');
    }
    const dryRun = dry_run !== undefined ? Boolean(dry_run) : dryRunMode;
    const isVxTarget = activeMode === 'vxace' && vxState.loaded && vxState.gameDir === targetDir;
    const vxStamp = vxWorkspaceGen;
    const res = await apiPostWrite(
      RPG_EXTRA_API.BACKUP_AUTO_RESTORE,
      {
        game_dir: targetDir,
        expected_game_dir: targetDir,
        snapshot_id: String(snapshot_id || ''),
        dry_run: dryRun,
      },
      dryRun,
      () => {
        if (disposed) throw new DOMException('已卸载', 'AbortError');
        if (isVxTarget && (vxStamp !== vxWorkspaceGen || vxState.gameDir !== targetDir)) {
          throw new DOMException('工作区已切换', 'AbortError');
        }
      },
    );
    if (disposed) return res;
    const saveLabel = String(res?.save_name || snapshot_id || '存档');
    showReceipt(`恢复自动备份 ${saveLabel}`, res, dryRun);
    if (dryRun) {
      setNotice(`预检通过：可将 ${saveLabel} 恢复至 ${res?.target_rel_path || saveLabel}（未落盘）`);
      return res;
    }
    setNotice(
      res?.pre_restore_snapshot_id
        ? `已恢复 ${saveLabel}（恢复前原存档已自动留底 ${res.pre_restore_snapshot_id}）`
        : `已恢复 ${saveLabel}`,
    );
    if (isVxTarget && vxStamp === vxWorkspaceGen && vxState.selectedSave) {
      await loadVxSave(vxState.selectedSave, { silent: true, fromMutation: true });
      await refreshVxBackups();
      renderAllViews();
    }
    return res;
  }

  // ------------------------------------------------------------------
  // 6. 装配统一控制台、5 大玩家主标签页与子视图
  // ------------------------------------------------------------------

  const hostApi = {
    ctx,
    isReadOnly,
    isDryRunMode: () => dryRunMode,
    isUnlocked: () => isArmed(),
    getMode: () => activeMode,
    getVxState: () => vxState,
    getMvState: () => mvState,
    getVxGen: () => vxWorkspaceGen,
    getMvGen: () => mvSessionGen,
    resolveRestoreTarget,
    formatError: formatBackendError,
    isDisposed: () => disposed,
    runTask,
    setNotice,
    setError,
    detectAndOpenDir: dir => changeGameDir(dir, true),
    openVxDir: dir => changeGameDir(dir, false),
    loadVxSave,
    refreshVxSave,
    switchMode,
    scanMvMzPorts,
    connectMvMz,
    launchMvMz,
    removeLibraryItem,
    restoreVxBackup,
    refreshMvOverview,
    mutateVx,
    washVxNames,
    mutateVxSounds,
    mutateMv,
    loadMvJct,
    downloadMvJct,
    copyMvJct,
    fetchVxDatabase: params => apiGet(RPG_API.VXACE_DATABASE, params),
    fetchVxSwitches: params => apiGet(RPG_API.VXACE_SWITCHES, params),
    fetchVxVariables: params => apiGet(RPG_API.VXACE_VARIABLES, params),
    fetchVxDiff: body => apiPostRead(RPG_API.VXACE_DIFF, body),
    fetchVxBackups: async () => {
      const list = await refreshVxBackups();
      return { items: list };
    },
    fetchMvInspect: params => apiGet(RPG_API.MVMZ_INSPECT, params),
    hasAutoBackupSupport,
    hasAutoBackupDiffSupport,
    hasVxLiveSupport,
    hasVxMapRoutesSupport,
    hasVxScoutSupport,
    hasVxRadarSupport,
    hasVxDoctorSupport,
    getAutoBackupGameDir,
    fetchAutoBackupStatus,
    fetchAutoBackupDiff,
    fetchVxLive,
    fetchVxMapRoutes,
    fetchVxScout,
    fetchVxDoctor,
    configureAutoBackup,
    runAutoBackupNow,
    restoreAutoBackup,
  };

  const launcher = createLauncherBar(hostApi);
  const quickPanel = createQuickPanel(hostApi);
  const inventoryView = createInventoryView(hostApi);
  const actorsView = createActorsView(hostApi);
  const mapDiffView = createMapDiffView(hostApi);
  const advancedView = createAdvancedView(hostApi);

  const viewMap = new Map([
    ['quick', quickPanel],
    ['inventory', inventoryView],
    ['actors', actorsView],
    ['map_diff', mapDiffView],
    ['advanced', advancedView],
  ]);

  const mainTabsBar = el('nav', '', 'jz-rpg-main-tabs');
  mainTabsBar.setAttribute('role', 'tablist');
  mainTabsBar.setAttribute('aria-label', 'RPG Studio 主功能导航');
  const mainTabButtons = new Map();
  const mainPanelsHost = el('div', '', 'jz-stack');

  for (const [id, label] of MAIN_TABS) {
    const btn = makeButton(mainTabsBar, label, () => switchTab(id));
    btn.setAttribute('role', 'tab');
    mainTabButtons.set(id, btn);
    const view = viewMap.get(id);
    if (view?.root) {
      view.root.hidden = true;
      mainPanelsHost.append(view.root);
    }
  }

  container.append(
    topbar,
    alertBox,
    toastBar,
    launcher.root,
    mainTabsBar,
    mainPanelsHost,
    devDrawer,
  );

  function renderAllViews() {
    if (disposed) return;
    launcher.syncState();
    quickPanel.render();
    inventoryView.render();
    actorsView.render();
    mapDiffView.render();
    advancedView.render();
  }

  function resetAllSubViews() {
    quickPanel.render();
    inventoryView.reset();
    actorsView.reset();
    mapDiffView.reset();
    advancedView.reset();
  }

  function switchTab(tabId) {
    activeTab = viewMap.has(tabId) ? tabId : 'quick';
    for (const [id, btn] of mainTabButtons.entries()) {
      const active = id === activeTab;
      btn.setAttribute('aria-selected', String(active));
      if (active) btn.classList.add('is-active');
      else btn.classList.remove('is-active');
    }
    for (const [id, view] of viewMap.entries()) {
      if (view?.root) view.root.hidden = id !== activeTab;
    }
    const targetView = viewMap.get(activeTab);
    if (targetView && typeof targetView.onTabEnter === 'function') {
      targetView.onTabEnter();
    }
  }

  function switchMode(mode, { forceEnter = false, skipAutoOverview = false, skipTabEnter = false } = {}) {
    const next = mode === 'mvmz' ? 'mvmz' : 'vxace';
    const changed = activeMode !== next;
    activeMode = next;
    updateStatusPill();
    renderAllViews();
    if (!skipAutoOverview && next === 'mvmz' && mvState.connected && !mvState.overview) {
      runTask(refreshMvOverview);
    }
    if (!skipTabEnter && (changed || forceEnter)) {
      const currentView = viewMap.get(activeTab);
      if (currentView && typeof currentView.onTabEnter === 'function') {
        currentView.onTabEnter();
      }
    }
  }

  // ------------------------------------------------------------------
  // 7. 初始化状态同步与完整回收
  // ------------------------------------------------------------------

  async function refreshStatus() {
    if (vxState.opening) return;
    const stamp = ++gen;
    const res = await apiGet(RPG_API.STATUS);
    if (disposed || stamp !== gen) return;
    pluginVersion = String(res.version || res.plugin_version || pluginVersion || '0.1.0');

    const vx = res.vxace || {};
    const mv = res.mvmz || {};

    const prevVxDir = vxState.gameDir;
    const prevVxLoaded = vxState.loaded;
    const prevMvConnected = mvState.connected;
    const prevMvWsUrl = mvState.wsUrl;

    const isVxActiveBackend = vx.loaded !== undefined ? Boolean(vx.loaded && vx.game_dir) : Boolean(vx.game_dir);
    let vxDirChanged = false;

    if (isVxActiveBackend) {
      const nextDir = String(vx.game_dir);
      vxDirChanged = prevVxDir !== nextDir;
      if (vxDirChanged) {
        vxWorkspaceGen += 1;
        vxSaveGen += 1;
        vxState.loadingSave = false;
        clearUndoState();
        vxState.saveData = null;
        vxState.backups = [];
        vxState.originalSoundNames.clear();
        vxState.selectedSave = '';
      }
      vxState.loaded = true;
      vxState.gameDir = nextDir;
      vxState.gameTitle = String(vx.game_title || '');
      vxState.saveInRoot = Boolean(vx.save_in_root);
      vxState.hasDataEx = Boolean(vx.has_dataex_cache);
      vxState.dataExBytes = vx.dataex_size_bytes ?? null;
      if (Array.isArray(vx.saves)) {
        vxState.saves = normalizeSaves(vx.saves);
        if (!vxState.selectedSave || !vxState.saves.some(s => s.name === vxState.selectedSave)) {
          vxState.saveData = null;
          vxState.selectedSave = pickInitialSaveName(vxState.saves);
        }
      }
      launcher.setDirValue(vxState.gameDir);
    } else {
      if (prevVxLoaded || prevVxDir) {
        vxDirChanged = true;
        vxWorkspaceGen += 1;
        vxSaveGen += 1;
        vxState.loadingSave = false;
        clearUndoState();
      }
      vxState.loaded = false;
      vxState.gameDir = '';
      vxState.gameTitle = '';
      vxState.saveInRoot = false;
      vxState.hasDataEx = false;
      vxState.dataExBytes = null;
      vxState.saves = [];
      vxState.selectedSave = '';
      vxState.saveData = null;
      vxState.backups = [];
      vxState.originalSoundNames.clear();
    }

    let mvChanged = false;
    if (mv.connected) {
      const nextWs = String(mv.ws_url || '');
      if (!prevMvConnected || (nextWs && prevMvWsUrl && nextWs !== prevMvWsUrl)) {
        mvChanged = true;
        mvSessionGen += 1;
        mvState.overview = null;
      }
      mvState.connected = true;
      mvState.engine = String(mv.engine || mv.rpgmaker_name || 'MV/MZ');
      mvState.engineVersion = String(mv.rpgmaker_version || mv.engine_version || '');
      mvState.title = String(mv.game_title || mv.title || '');
      mvState.wsUrl = nextWs;
      mvState.port = mv.port || extractPortFromWsUrl(mvState.wsUrl);
    } else {
      if (prevMvConnected) {
        mvChanged = true;
        mvSessionGen += 1;
      }
      mvState.connected = false;
      mvState.engine = '';
      mvState.engineVersion = '';
      mvState.title = '';
      mvState.wsUrl = '';
      mvState.port = null;
      mvState.overview = null;
    }

    if (vxDirChanged || mvChanged) {
      resetAllSubViews();
    }

    const currentHasSession = activeMode === 'mvmz' ? mvState.connected : vxState.loaded;
    if (!statusInitialized || !currentHasSession) {
      if (mvState.connected && !vxState.loaded) {
        activeMode = 'mvmz';
      } else if (vxState.loaded && !mvState.connected) {
        activeMode = 'vxace';
      } else if (!statusInitialized && vxState.loaded) {
        activeMode = 'vxace';
      }
    }
    statusInitialized = true;

    updateStatusPill();
    await refreshLibrary();
    if (disposed || stamp !== gen) return;
    if (vxState.loaded && vxState.selectedSave && !vxState.saveData) {
      try {
        await loadVxSave(vxState.selectedSave, { silent: true, fromMutation: true });
      } finally {
        await refreshVxBackups();
      }
      renderAllViews();
    } else if (vxState.loaded && vxDirChanged) {
      await refreshVxBackups();
      renderAllViews();
    } else if (mvState.connected && !mvState.overview) {
      try {
        await refreshMvOverview({ notifyTabEnter: false });
      } catch (err) {
        if (!isMvInspectNotReadyError(err)) throw err;
        renderAllViews();
      }
    } else {
      renderAllViews();
    }
  }

  async function refreshAll() {
    await refreshStatus();
    if (disposed || vxState.opening) return;
    if (activeMode === 'vxace' && vxState.loaded) {
      try {
        if (vxState.selectedSave) {
          await loadVxSave(vxState.selectedSave, { silent: true });
        }
      } finally {
        await refreshVxBackups();
        await advancedView.syncExternalChange({ backups: true });
      }
    } else if (activeMode === 'mvmz' && mvState.connected) {
      await refreshMvOverview();
      await advancedView.syncExternalChange({ swVar: true, resetPage: false });
    }
    setNotice('状态已刷新');
  }

  if (!isReadOnly) {
    armTimer = setInterval(updateLockUI, 1000);
  }

  if (typeof ctx.target?.onChange === 'function') {
    const offTarget = ctx.target.onChange(() => {
      if (armSource === 'trainer') clearArm();
    });
    if (typeof offTarget === 'function') unsubs.push(offTarget);
  }

  updateStatusPill();
  updateLockUI();
  switchTab('quick');
  renderAllViews();
  runTask(refreshStatus);

  return () => {
    if (disposed) return;
    disposed = true;
    gen++;
    jctGen++;
    vxWorkspaceGen++;
    vxSaveGen++;
    mvSessionGen++;
    clearLaunchPoll();
    clearPendingObjectUrls();
    controller.abort();
    if (armTimer !== null) {
      clearInterval(armTimer);
      armTimer = null;
    }
    for (const off of unsubs) {
      try {
        off();
      } catch {
        // 清理阶段容错
      }
    }
    unsubs.length = 0;
    armToken = '';
    armUntil = 0;
    armSource = '';
    undoPaths = [];
    lastUndoLabel = '';
    vxState.originalSoundNames.clear();
    vxState.saveData = null;
    vxState.backups = [];
    mvState.gameDir = '';
    mvState.overview = null;
    mvState.lastJct = null;
    libraryItemsCache = [];

    launcher.dispose();
    quickPanel.dispose();
    inventoryView.dispose();
    actorsView.dispose();
    mapDiffView.dispose();
    advancedView.dispose();

    if (lockBtn) lockBtn.onclick = null;
    if (btnRefresh) btnRefresh.onclick = null;
    if (btnToastUndo) btnToastUndo.onclick = null;
    if (btnToastClose) btnToastClose.onclick = null;
    if (dryRunChk) dryRunChk.onchange = null;
    for (const btn of mainTabButtons.values()) btn.onclick = null;

    container.classList?.remove('jz-rpg');
    container.replaceChildren();
  };
}

export function activate(ctx) {
  ensureStylesheet();
  ctx.registerPanel(PLUGIN_ID, {
    title: 'RPG Studio',
    icon: '✦',
    iconPath: RPG_ICON_PATH,
    order: 36,
    mount: mountPanel,
  });
}
