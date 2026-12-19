// RPG Studio 快捷修改面板与统一游戏控制台（零技术黑话、首屏直达修改）
// 严格遵守 CSP：纯 DOM 构造、零动态脚本、零内联样式、零本地持久化

import {
  el,
  makeButton,
  makeSelect,
  fillSelect,
  makeField,
  makeEmpty,
  makeToggleCard,
  makeSegmented,
  fmtVal,
  fmtGold,
  parseStrictInt,
  HARSH_SOUND_INDICES,
  MOVE_SPEED_STEPS,
  GOLD_PRESETS,
} from './rpg_dom.js';

const GOLD_MAX = 999999999;
const DATAEX_WARN_BYTES = 16 * 1024 * 1024;

const LAUNCH_WARNING_ZH = Object.freeze({
  disable_devtools_flag: '检测到游戏 package.json 包含 --disable-devtools 限制，带调试端口启动后可能无法开放调试接口；如需调试请先备份并移除该参数。',
  steam_drm_detected: '检测到 Steam DRM 组件（steam_api），直接启动游戏可能被 Steam 客户端接管并丢弃调试端口参数；建议在 Steam 启动选项添加调试端口或通过 Steam 启动后再扫描连接。',
});

function formatLaunchWarning(raw) {
  const key = String(raw || '').trim();
  if (!key) return '';
  if (Object.prototype.hasOwnProperty.call(LAUNCH_WARNING_ZH, key)) {
    return LAUNCH_WARNING_ZH[key];
  }
  if (/disable[-_]?devtools/i.test(key)) return LAUNCH_WARNING_ZH.disable_devtools_flag;
  if (/steam/i.test(key)) return LAUNCH_WARNING_ZH.steam_drm_detected;
  return key;
}

function clearHandlersRecursive(node) {
  if (!node || typeof node !== 'object') return;
  if ('onclick' in node) node.onclick = null;
  if ('onchange' in node) node.onchange = null;
  if ('oninput' in node) node.oninput = null;
  if ('onkeydown' in node) node.onkeydown = null;
  const kids = node.children;
  if (kids && typeof kids.length === 'number') {
    for (let i = 0; i < kids.length; i += 1) {
      clearHandlersRecursive(kids[i]);
    }
  }
}

function resetContainer(container) {
  clearHandlersRecursive(container);
  container.replaceChildren();
}

function formatBytes(bytes) {
  const num = Number(bytes);
  if (!Number.isFinite(num) || num <= 0) return '';
  if (num >= 1024 * 1024) return `${(num / (1024 * 1024)).toFixed(1)} MiB`;
  if (num >= 1024) return `${(num / 1024).toFixed(1)} KiB`;
  return `${Math.trunc(num)} B`;
}

function shortenPath(fullPath, maxLen = 48) {
  const raw = String(fullPath || '').trim();
  if (!raw || raw.length <= maxLen) return raw;
  const sep = raw.includes('\\') ? '\\' : '/';
  const parts = raw.split(/[\\/]+/).filter(Boolean);
  if (parts.length <= 2) {
    return `${raw.slice(0, maxLen - 1)}…`;
  }
  const head = parts[0];
  const tail = parts.slice(-2).join(sep);
  const compact = `${head}${sep}...${sep}${tail}`;
  if (compact.length <= maxLen) return compact;
  const last = parts[parts.length - 1];
  const shortest = `${head}${sep}...${sep}${last}`;
  return shortest.length <= maxLen ? shortest : `...${sep}${last.slice(-(maxLen - 4))}`;
}

function basenameOf(fullPath) {
  const raw = String(fullPath || '').trim().replace(/[\\/]+$/, '');
  if (!raw) return '';
  const parts = raw.split(/[\\/]+/).filter(Boolean);
  return parts.length > 0 ? parts[parts.length - 1] : raw;
}

function truncateText(text, maxLen = 64) {
  const raw = String(text || '').trim();
  if (raw.length <= maxLen) return raw;
  return `${raw.slice(0, maxLen - 1)}…`;
}

function normalizeEngineCode(rawEngine) {
  const low = String(rawEngine || '').trim().toLowerCase();
  if (!low) return 'unknown';
  if (low === 'vxace' || low === 'vx_ace' || low === 'vx ace' || low === 'rgss3') return 'vxace';
  if (low === 'mz' || low === 'rpgmaker_mz' || low === 'rpg maker mz') return 'mz';
  if (low === 'mv' || low === 'rpgmaker_mv' || low === 'rpg maker mv') return 'mv';
  if (low === 'mvmz' || low === 'mv/mz' || low.includes('mv') || low.includes('mz')) return 'mvmz';
  return low;
}

function formatEngineBadge(rawEngine) {
  const code = normalizeEngineCode(rawEngine);
  if (code === 'vxace') return 'VX Ace';
  if (code === 'mz') return 'MZ';
  if (code === 'mv') return 'MV';
  if (code === 'mvmz') return 'MV/MZ';
  const raw = String(rawEngine || '').trim();
  return raw || 'RPG';
}

function isMvMzEngine(rawEngine) {
  const code = normalizeEngineCode(rawEngine);
  return code === 'mv' || code === 'mz' || code === 'mvmz';
}

function isVxAceEngine(rawEngine) {
  return normalizeEngineCode(rawEngine) === 'vxace';
}

function extractSaveName(entry) {
  if (typeof entry === 'string') return entry;
  if (entry && typeof entry === 'object') {
    return String(entry.name || entry.save_name || '');
  }
  return '';
}

function formatSaveOptionLabel(entry) {
  const name = extractSaveName(entry);
  if (!name) return '';
  if (entry && typeof entry === 'object') {
    if (entry.error) return `${name}（解析异常）`;
    const playtime = entry.playtime_s || entry.playtime || '';
    if (playtime) return `${name} (${playtime})`;
    const sizeText = formatBytes(entry.size);
    if (sizeText) return `${name} (${sizeText})`;
  }
  return name;
}

function extractExecutables(info) {
  if (!info || typeof info !== 'object') return [];
  const rawList = info.executables || info.exe_candidates || info.exes || [];
  const names = [];
  const seen = new Set();
  const pushName = raw => {
    const clean = String(raw || '').trim();
    if (!clean || seen.has(clean)) return;
    seen.add(clean);
    names.push(clean);
  };
  if (info.exe_name) pushName(info.exe_name);
  if (Array.isArray(rawList)) {
    for (const item of rawList) {
      if (typeof item === 'string') {
        pushName(item);
      } else if (item && typeof item === 'object') {
        pushName(item.name || item.exe_name || basenameOf(item.path));
      }
    }
  }
  return names;
}

function extractPortFromWsUrl(wsUrl) {
  const match = /:(\d+)(?:\/|$)/.exec(String(wsUrl || ''));
  return match ? Number(match[1]) : null;
}

function normalizePathKey(p) {
  return String(p || '').trim().replace(/[\\/]+$/, '').toLowerCase();
}

function computePresetGold(preset, currentGold) {
  const base = Number.isFinite(Number(currentGold)) ? Math.trunc(Number(currentGold)) : 0;
  let target = base;
  if (preset && typeof preset === 'object') {
    if (preset.set !== undefined && preset.set !== null) {
      target = Number(preset.set);
    } else if (preset.delta !== undefined && preset.delta !== null) {
      target = base + Number(preset.delta);
    } else if (preset.value !== undefined && preset.value !== null) {
      target = Number(preset.value);
    }
  }
  if (!Number.isFinite(target)) target = base;
  return Math.max(0, Math.min(GOLD_MAX, Math.trunc(target)));
}

function formatSceneName(rawScene) {
  const name = String(rawScene || '').trim();
  if (!name) return '—';
  const known = {
    Scene_Map: '地图探索',
    Scene_Title: '标题画面',
    Scene_Menu: '主菜单',
    Scene_Battle: '战斗中',
    Scene_Shop: '商店',
    Scene_Save: '存档界面',
    Scene_Load: '读档界面',
  };
  return known[name] ? `${known[name]} (${name})` : name;
}

// ==================================================================
// 1. 统一游戏控制台顶条（LauncherBar）
// ==================================================================

export function createLauncherBar(hostApi) {
  const isReadOnly = Boolean(hostApi?.isReadOnly);

  let disposed = false;
  let libraryItems = [];
  let detectedInfo = null;
  let scanTargets = [];
  let libraryExpanded = true;
  let libraryUserToggled = false;

  const root = el('section', '', 'jz-card jz-rpg-launcher');

  // --- 第一行：统一游戏入口栏 ---
  const entryRow = el('div', '', 'jz-rpg-form-grid jz-rpg-launcher-row');
  const dirInput = makeField(entryRow, '游戏目录路径', {
    placeholder: '粘贴任意 VX Ace / MV / MZ 游戏文件夹路径',
    labelClass: 'jz-rpg-grow',
    inputClass: 'jz-rpg-input-wide',
  });

  const submitDetectOpen = () => {
    if (disposed) return;
    hostApi.runTask(async () => {
      const dir = dirInput.value.trim();
      if (!dir) {
        throw new Error('请先粘贴或输入游戏文件夹路径');
      }
      await hostApi.detectAndOpenDir(dir);
    });
  };

  dirInput.onkeydown = ev => {
    if (ev && ev.key === 'Enter' && !ev.isComposing) {
      ev.preventDefault?.();
      submitDetectOpen();
    }
  };

  const btnDetectOpen = makeButton(
    entryRow,
    '自动识别并打开',
    submitDetectOpen,
    'jz-btn',
  );

  const btnScanMv = makeButton(
    entryRow,
    '扫描运行中 MV/MZ',
    () => {
      if (disposed) return;
      hostApi.runTask(() => hostApi.scanMvMzPorts());
    },
  );

  const modeBar = el('div', '', 'jz-rpg-mode-bar');
  modeBar.setAttribute('role', 'tablist');
  modeBar.setAttribute('aria-label', '切换游戏引擎模式');

  const btnModeVx = makeButton(modeBar, 'VX Ace 离线', () => {
    if (disposed) return;
    hostApi.switchMode('vxace');
  });
  btnModeVx.setAttribute('role', 'tab');

  const btnModeMv = makeButton(modeBar, 'MV・MZ 实时', () => {
    if (disposed) return;
    hostApi.switchMode('mvmz');
  });
  btnModeMv.setAttribute('role', 'tab');

  entryRow.append(modeBar);

  // --- 第二块：当前活跃会话控制条 ---
  const sessionStrip = el('div', '', 'jz-rpg-status-strip');
  sessionStrip.hidden = true;
  const vxSaveSelect = makeSelect(null, 'VX Ace 存档槽');

  // --- 第三块：MV/MZ 识别引导卡片 & 扫描目标列表 & 手动连接折叠条 ---
  const detectBanner = el('div', '', 'jz-rpg-detect-banner');
  detectBanner.hidden = true;

  const scanWrap = el('div', '', 'jz-stack');
  scanWrap.hidden = true;

  const manualDetails = el('details', '', 'jz-rpg-dev-drawer');
  const manualSummary = el('summary', '手动输入 MV/MZ 回环端口或 ws_url');
  const manualBody = el('div', '', 'jz-rpg-dev-body');
  const manualForm = el('div', '', 'jz-rpg-form-grid');

  const manualPortInput = makeField(manualForm, '回环 CDP 端口', {
    type: 'number',
    min: 1,
    max: 65535,
    placeholder: '9222',
    inputClass: 'jz-rpg-input-num',
  });

  const manualWsInput = makeField(manualForm, '或回环 ws_url（二选一）', {
    placeholder: 'ws://127.0.0.1:9222/devtools/page/...',
    labelClass: 'jz-rpg-grow',
    inputClass: 'jz-rpg-input-wide',
  });

  const submitManualConnect = () => {
    if (disposed) return;
    hostApi.runTask(async () => {
      const wsText = manualWsInput.value.trim();
      const portText = manualPortInput.value.trim();
      if (wsText) {
        await hostApi.connectMvMz({ ws_url: wsText });
        return;
      }
      if (portText) {
        const port = parseStrictInt(portText, '回环 CDP 端口', { min: 1, max: 65535 });
        await hostApi.connectMvMz({ port });
        return;
      }
      throw new Error('请输入回环端口（如 9222）或 ws_url');
    });
  };

  const onManualKeyDown = ev => {
    if (ev && ev.key === 'Enter' && !ev.isComposing) {
      ev.preventDefault?.();
      submitManualConnect();
    }
  };
  manualPortInput.onkeydown = onManualKeyDown;
  manualWsInput.onkeydown = onManualKeyDown;

  const btnManualConnect = makeButton(
    manualForm,
    '连接 MV / MZ',
    submitManualConnect,
    'jz-btn',
  );

  manualBody.append(manualForm);
  manualDetails.append(manualSummary, manualBody);

  // --- 第四块：最近打开的游戏库 ---
  const libSection = el('div', '', 'jz-stack');
  libSection.hidden = true;

  const libHead = el('div', '', 'jz-rpg-section-head');
  const libTitle = el('h3', '最近打开的游戏');
  const btnToggleLib = makeButton(libHead, '收起游戏库', () => {
    if (disposed) return;
    libraryUserToggled = true;
    libraryExpanded = !libraryExpanded;
    updateLibCollapse();
  });
  libHead.prepend(libTitle);

  const libGrid = el('div', '', 'jz-rpg-lib-grid');
  libSection.append(libHead, libGrid);

  root.append(entryRow, sessionStrip, detectBanner, scanWrap, manualDetails, libSection);

  function updateLibCollapse() {
    libGrid.hidden = !libraryExpanded;
    btnToggleLib.textContent = libraryExpanded ? '收起游戏库' : '展开游戏库';
    btnToggleLib.setAttribute('aria-expanded', libraryExpanded ? 'true' : 'false');
  }

  function renderSessionStrip() {
    resetContainer(sessionStrip);
    const mode = hostApi.getMode();
    const vx = hostApi.getVxState() || {};
    const mv = hostApi.getMvState() || {};

    if (mode === 'vxace' && vx.loaded) {
      sessionStrip.hidden = false;
      sessionStrip.append(
        el('span', `VX Ace · ${vx.gameTitle || basenameOf(vx.gameDir) || '已加载游戏'}`, 'jz-badge jz-rpg-badge-on'),
      );

      const saves = Array.isArray(vx.saves) ? vx.saves : [];
      const entries = saves
        .map(item => [extractSaveName(item), formatSaveOptionLabel(item)])
        .filter(([val]) => Boolean(val));

      fillSelect(
        vxSaveSelect,
        entries.length > 0 ? entries : [['', '未发现存档文件']],
        vx.selectedSave || (entries[0]?.[0] || ''),
      );
      vxSaveSelect.disabled = vx.opening || entries.length === 0;
      vxSaveSelect.onchange = () => {
        if (disposed || vx.opening || !vxSaveSelect.value) return;
        hostApi.runTask(() => hostApi.loadVxSave(vxSaveSelect.value));
      };
      sessionStrip.append(vxSaveSelect);

      const btnReload = makeButton(sessionStrip, '重新读取', () => {
        if (disposed) return;
        hostApi.runTask(() => {
          if (typeof hostApi.refreshVxSave === 'function') {
            return hostApi.refreshVxSave();
          }
          if (vxSaveSelect.value) {
            return hostApi.loadVxSave(vxSaveSelect.value);
          }
          return null;
        });
      });
      btnReload.disabled = vx.opening || entries.length === 0;

      if (vx.hasDataEx) {
        const sizeLabel = formatBytes(vx.dataExBytes);
        const isLarge = Number(vx.dataExBytes || 0) > DATAEX_WARN_BYTES;
        const dxText = sizeLabel ? `DataEx 缓存 ${sizeLabel}` : '检测到 DataEx 缓存';
        const dxBadge = el('span', dxText, isLarge ? 'jz-badge jz-rpg-badge-warn' : 'jz-badge');
        if (isLarge) {
          dxBadge.setAttribute('title', '超大 DataEx.rvdata2 缓存默认跳过自动同步');
        }
        sessionStrip.append(dxBadge);
      }

      if (Array.isArray(vx.backups) && vx.backups.length > 0) {
        sessionStrip.append(el('span', `备份 ${vx.backups.length} 份`, 'jz-badge'));
      }
      return;
    }

    if (mode === 'mvmz' && mv.connected) {
      sessionStrip.hidden = false;
      const engineName = [mv.engine || mv.overview?.engine || 'MV/MZ', mv.engineVersion || mv.overview?.engine_version || '']
        .filter(Boolean)
        .join(' ');
      sessionStrip.append(el('span', `已连接：${engineName}`, 'jz-badge jz-rpg-badge-on'));

      const gameTitle = mv.title || mv.overview?.title || '';
      if (gameTitle) {
        sessionStrip.append(el('span', gameTitle, 'jz-badge'));
      }
      if (mv.port) {
        sessionStrip.append(el('span', `端口 ${mv.port}`, 'jz-badge jz-rpg-mono'));
      }

      makeButton(sessionStrip, '刷新实时数据', () => {
        if (disposed) return;
        hostApi.runTask(() => hostApi.refreshMvOverview());
      });
      return;
    }

    sessionStrip.hidden = true;
  }

  function renderDetectBanner() {
    resetContainer(detectBanner);
    const mv = hostApi.getMvState() || {};
    if (!detectedInfo || !isMvMzEngine(detectedInfo.engine)) {
      detectBanner.hidden = true;
      return;
    }

    detectBanner.hidden = false;
    const engineLabel = formatEngineBadge(detectedInfo.engine);
    const gameDir = String(detectedInfo.game_dir || detectedInfo.dir || '');
    const title = String(detectedInfo.game_title || detectedInfo.title || basenameOf(gameDir) || '未命名游戏');

    const copyBox = el('div', '', 'jz-rpg-detect-copy');
    copyBox.append(el('div', `${mv.connected ? '待启动（连接后切换）' : '已识别'} RPG Maker ${engineLabel}：《${title}》`, 'jz-rpg-detect-title'));

    const descText = gameDir
      ? `游戏目录：${shortenPath(gameDir, 64)} · 支持白帽带调试端口启动并自动连接，或扫描已运行窗口直连。`
      : '支持白帽带调试端口启动并自动连接，或扫描本机已运行窗口直连。';
    const descEl = el('div', descText, 'jz-rpg-detect-desc');
    if (gameDir) descEl.setAttribute('title', gameDir);
    copyBox.append(descEl);

    const rawWarnings = Array.isArray(detectedInfo.launch_warnings) ? detectedInfo.launch_warnings : [];
    for (const rawWarn of rawWarnings) {
      const warnText = formatLaunchWarning(rawWarn);
      if (!warnText) continue;
      const warnEl = el('p', `⚠️ ${warnText}`, 'jz-rpg-detect-warn');
      warnEl.setAttribute('role', 'status');
      copyBox.append(warnEl);
    }

    const actions = el('div', '', 'jz-rpg-actions');
    const exeList = extractExecutables(detectedInfo);
    let exeSelect = null;

    if (!isReadOnly && exeList.length > 1) {
      const exeEntries = exeList.map(name => [name, name]);
      exeSelect = makeSelect(actions, '选择启动程序', exeEntries, detectedInfo.exe_name || exeList[0]);
    }

    if (!isReadOnly) {
      makeButton(
        actions,
        '带调试端口启动并自动连接',
        () => {
          if (disposed) return;
          const chosenExe = exeSelect ? exeSelect.value : (detectedInfo.exe_name || exeList[0] || '');
          hostApi.runTask(() => hostApi.launchMvMz(gameDir, chosenExe));
        },
        'jz-btn',
      );
    }

    makeButton(actions, '扫描已运行窗口', () => {
      if (disposed) return;
      hostApi.runTask(() => hostApi.scanMvMzPorts());
    });

    detectBanner.append(copyBox, actions);
  }

  function renderScanTargets() {
    resetContainer(scanWrap);
    if (!Array.isArray(scanTargets) || scanTargets.length === 0) {
      scanWrap.hidden = true;
      return;
    }

    scanWrap.hidden = false;
    const head = el('div', '', 'jz-rpg-section-head');
    head.append(el('h3', `发现 ${scanTargets.length} 个运行中的回环调试窗口`));
    makeButton(head, '隐藏列表', () => {
      if (disposed) return;
      scanTargets = [];
      renderScanTargets();
    });

    const listBox = el('div', '', 'jz-rpg-scan-list');
    for (const target of scanTargets) {
      if (!target || typeof target !== 'object') continue;
      const wsUrl = String(target.ws_url || target.webSocketDebuggerUrl || '');
      const port = target.port ?? extractPortFromWsUrl(wsUrl);
      const title = String(target.title || target.game_title || target.name || '运行中的窗口');
      const urlText = String(target.url || target.page_url || wsUrl || '');

      const row = el('div', '', 'jz-rpg-scan-item');
      const meta = el('div', '', 'jz-rpg-scan-meta');

      const topLine = el('div', '', 'jz-rpg-status-strip');
      if (port) {
        topLine.append(el('span', `端口 ${port}`, 'jz-rpg-engine-badge'));
      }
      if (target.is_rpg_maker || target.rpgmaker || target.engine) {
        topLine.append(el('span', target.engine ? formatEngineBadge(target.engine) : 'RPG Maker', 'jz-badge jz-rpg-badge-on'));
      }
      topLine.append(el('strong', title));
      meta.append(topLine);

      if (urlText) {
        const urlEl = el('span', truncateText(urlText, 76), 'jz-rpg-lib-card-path');
        urlEl.setAttribute('title', urlText);
        meta.append(urlEl);
      }

      const btnConnect = makeButton(
        row,
        '一键连接',
        () => {
          if (disposed) return;
          const payload = wsUrl ? { ws_url: wsUrl } : { port: Number(port) };
          hostApi.runTask(() => hostApi.connectMvMz(payload));
        },
        'jz-btn',
      );
      if (!wsUrl && !port) {
        btnConnect.disabled = true;
      }

      row.prepend(meta);
      listBox.append(row);
    }

    scanWrap.append(head, listBox);
  }

  function renderLibrary() {
    resetContainer(libGrid);
    if (!Array.isArray(libraryItems) || libraryItems.length === 0) {
      libSection.hidden = true;
      return;
    }

    libSection.hidden = false;
    libTitle.textContent = `最近打开的游戏（${libraryItems.length}）`;

    const mode = hostApi.getMode();
    const vx = hostApi.getVxState() || {};
    const mv = hostApi.getMvState() || {};
    const hasActiveGame = Boolean((mode === 'vxace' && vx.loaded) || (mode === 'mvmz' && mv.connected));
    if (!libraryUserToggled) {
      libraryExpanded = !hasActiveGame;
    }
    updateLibCollapse();

    const activeVxDirKey = mode === 'vxace' && vx.loaded ? normalizePathKey(vx.gameDir) : '';
    const detectedDirKey = detectedInfo ? normalizePathKey(detectedInfo.game_dir || detectedInfo.dir) : '';
    const activeMvTitle = mode === 'mvmz' && mv.connected ? String(mv.title || mv.overview?.title || '').trim() : '';
    const activeMvPort = mode === 'mvmz' && mv.connected && mv.port ? Number(mv.port) : null;

    for (const item of libraryItems) {
      if (!item || typeof item !== 'object') continue;
      const gameDir = String(item.game_dir || item.dir || item.path || '').trim();
      if (!gameDir) continue;

      const engineTag = formatEngineBadge(item.engine || item.kind);
      const title = String(item.game_title || item.title || item.name || basenameOf(gameDir) || '未命名游戏');
      const itemDirKey = normalizePathKey(gameDir);

      const isMvItem = isMvMzEngine(item.engine || item.kind);
      const isMvMatch = mode === 'mvmz' && mv.connected && isMvItem && (
        (activeMvTitle && title === activeMvTitle)
        || (activeMvPort && Number(item.last_port) === activeMvPort)
      );
      const card = el('div', '', 'jz-rpg-lib-card');
      if (
        (activeVxDirKey && itemDirKey === activeVxDirKey)
        || (detectedDirKey && itemDirKey === detectedDirKey)
        || isMvMatch
      ) {
        card.classList.add('is-active');
      }

      const cardHead = el('div', '', 'jz-rpg-lib-card-head');
      cardHead.append(
        el('span', title, 'jz-rpg-lib-card-title'),
        el('span', engineTag, 'jz-rpg-engine-badge'),
      );

      const pathEl = el('div', shortenPath(gameDir, 44), 'jz-rpg-lib-card-path');
      pathEl.setAttribute('title', gameDir);

      const cardActions = el('div', '', 'jz-rpg-lib-card-actions');
      makeButton(
        cardActions,
        '打开',
        () => {
          if (disposed) return;
          dirInput.value = gameDir;
          hostApi.runTask(() => {
            if (isVxAceEngine(item.engine || item.kind) && typeof hostApi.openVxDir === 'function') {
              return hostApi.openVxDir(gameDir);
            }
            return hostApi.detectAndOpenDir(gameDir);
          });
        },
        'jz-btn',
      );

      if (!isReadOnly) {
        makeButton(
          cardActions,
          '移除',
          () => {
            if (disposed) return;
            hostApi.runTask(() => hostApi.removeLibraryItem(gameDir));
          },
          'jz-rpg-chip-btn',
        );
      }

      card.append(cardHead, pathEl, cardActions);
      libGrid.append(card);
    }
  }

  function syncModePills() {
    const mode = hostApi.getMode();
    const isVx = mode === 'vxace';
    const isMv = mode === 'mvmz';
    btnModeVx.setAttribute('aria-selected', isVx ? 'true' : 'false');
    btnModeMv.setAttribute('aria-selected', isMv ? 'true' : 'false');
    if (isVx) {
      btnModeVx.classList.add('is-active');
      btnModeMv.classList.remove('is-active');
    } else {
      btnModeVx.classList.remove('is-active');
      btnModeMv.classList.add('is-active');
    }
  }

  function syncState() {
    if (disposed) return;
    syncModePills();
    renderSessionStrip();
    renderDetectBanner();
    renderLibrary();
  }

  function setDirValue(dir) {
    if (disposed) return;
    dirInput.value = String(dir ?? '');
  }

  function setLibrary(items) {
    if (disposed) return;
    libraryItems = Array.isArray(items) ? items.slice() : [];
    renderLibrary();
  }

  function setDetected(info) {
    if (disposed) return;
    detectedInfo = info && typeof info === 'object' ? { ...info } : null;
    renderDetectBanner();
    renderLibrary();
  }

  function setScanTargets(targets) {
    if (disposed) return;
    scanTargets = Array.isArray(targets) ? targets.slice() : [];
    renderScanTargets();
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    btnDetectOpen.onclick = null;
    btnScanMv.onclick = null;
    btnModeVx.onclick = null;
    btnModeMv.onclick = null;
    btnManualConnect.onclick = null;
    btnToggleLib.onclick = null;
    dirInput.onkeydown = null;
    manualPortInput.onkeydown = null;
    manualWsInput.onkeydown = null;
    vxSaveSelect.onchange = null;
    vxSaveSelect.replaceChildren();
    libraryItems = [];
    detectedInfo = null;
    scanTargets = [];
    resetContainer(root);
  }

  syncState();

  return {
    root,
    setDirValue,
    setLibrary,
    setDetected,
    setScanTargets,
    syncState,
    dispose,
  };
}

// ==================================================================
// 2. 玩家首屏「⚡ 快捷修改」面板（QuickPanel）
// ==================================================================

export function createQuickPanel(hostApi) {
  const isReadOnly = Boolean(hostApi?.isReadOnly);
  const root = el('div', '', 'jz-stack');
  let disposed = false;

  function isDryRun() {
    return typeof hostApi.isDryRunMode === 'function' ? Boolean(hostApi.isDryRunMode()) : false;
  }

  function buildKpiCard(parent, label, value) {
    const box = el('div', '', 'jz-rpg-hero-stat');
    box.append(
      el('span', label, 'jz-rpg-hero-stat-label'),
      el('strong', value, 'jz-rpg-hero-stat-value'),
    );
    parent.append(box);
  }

  function buildActionCard(parent, title, desc, onClick, disabled = false) {
    const btn = el('button', '', 'jz-rpg-action-card');
    btn.type = 'button';
    btn.disabled = Boolean(disabled);
    btn.append(
      el('span', title, 'jz-rpg-action-card-title'),
      el('span', desc, 'jz-rpg-action-card-desc'),
    );
    btn.onclick = onClick;
    parent.append(btn);
    return btn;
  }

  function renderEmptyGuide(title, detail, actionLabel = '', actionFn = null) {
    const card = el('section', '', 'jz-card jz-stack');
    card.append(makeEmpty(hostApi.ctx, title, detail));
    if (actionLabel && typeof actionFn === 'function') {
      const bar = el('div', '', 'jz-rpg-actions');
      makeButton(bar, actionLabel, actionFn, 'jz-btn');
      card.append(bar);
    }
    root.append(card);
  }

  function render() {
    if (disposed) return;
    resetContainer(root);

    const mode = hostApi.getMode();
    const vx = hostApi.getVxState() || {};
    const mv = hostApi.getMvState() || {};

    const isVxActive = mode === 'vxace';
    if (isVxActive && vx.opening) return;
    const stamp = hostApi.getVxGen();
    const snapshot = isVxActive ? (vx.loaded ? vx.saveData : null) : (mv.connected ? mv.overview : null);

    // 尚未加载 / 尚未连接时的友好玩家引导
    if (!snapshot) {
      if (isVxActive && vx.loaded && !vx.saveData) {
        const saveList = Array.isArray(vx.saves) ? vx.saves : [];
        if (saveList.length === 0) {
          const saveHint = vx.saveInRoot ? '游戏根目录下的 Save*.rvdata2' : 'Save/ 目录下的 .rvdata2 存档';
          renderEmptyGuide(
            '已打开 VX Ace 游戏目录，但当前暂无存档',
            `未在 ${saveHint} 检测到已有存档；请先进入游戏保存一次进度后再点击刷新，或前往「⚙️ 高级与开关」调整系统音效与查看历史备份。`,
          );
        } else {
          renderEmptyGuide(
            '已打开游戏目录，请选择一个有效存档',
            '请在上方会话条中选择要修改的 .rvdata2 存档槽；若当前槽位损坏，可切换其他存档或前往「历史备份」恢复。',
          );
        }
        return;
      }
      if (!isVxActive && mv.connected && !mv.overview) {
        renderEmptyGuide(
          '已连接运行中的 MV / MZ 游戏',
          '请确认游戏已进入可操作画面，然后点击下方按钮同步实时角色与状态数据。',
          '刷新实时数据',
          () => hostApi.runTask(() => hostApi.refreshMvOverview()),
        );
        return;
      }
      if (isVxActive && !vx.loaded && mv.connected && mv.overview) {
        renderEmptyGuide(
          '当前已连接 MV / MZ 实时游戏',
          '你可以切回 MV・MZ 实时模式继续修改，或在上方粘贴 VX Ace 游戏目录打开离线存档。',
          '切换到 MV・MZ 实时',
          () => hostApi.switchMode('mvmz'),
        );
        return;
      }
      if (!isVxActive && !mv.connected && vx.loaded && vx.saveData) {
        renderEmptyGuide(
          '当前已加载 VX Ace 离线存档',
          '你可以切回 VX Ace 离线模式继续修改，或在上方扫描并连接运行中的 MV / MZ 游戏。',
          '切换到 VX Ace 离线',
          () => hostApi.switchMode('vxace'),
        );
        return;
      }
      renderEmptyGuide(
        '先打开一个游戏，马上开始修改',
        '在上方粘贴任意 VX Ace / MV / MZ 游戏文件夹路径并点击「自动识别并打开」，也可从最近打开的游戏库一键载入，或点击「扫描运行中 MV/MZ」直连正在玩的游戏。',
      );
      return;
    }

    const player = snapshot.player && typeof snapshot.player === 'object' ? snapshot.player : {};
    const system = snapshot.system && typeof snapshot.system === 'object' ? snapshot.system : {};
    const currentGold = snapshot.gold;
    const rawSpeed = Number(player.move_speed);
    const currentSpeed = rawSpeed >= 1 && rawSpeed <= 6 ? Math.trunc(rawSpeed) : 4;

    const currentVx = () => !disposed && hostApi.getMode() === 'vxace'
      && stamp === hostApi.getVxGen() && snapshot === hostApi.getVxState().saveData;

    const commitMutation = async (operations, label) => {
      if (isReadOnly) return;
      if (isVxActive) {
        if (!currentVx()) return;
        await hostApi.mutateVx(operations, label);
      } else {
        await hostApi.mutateMv(operations, label);
      }
    };

    // --- 第 1 段：Hero 概览横幅 ---
    const heroCard = el('section', '', 'jz-card jz-rpg-hero');
    const heroTop = el('div', '', 'jz-rpg-hero-top');
    const heroTitleWrap = el('div');

    const heroTitleText = isVxActive
      ? (vx.gameTitle || basenameOf(vx.gameDir) || 'RPG Maker VX Ace 游戏')
      : (mv.title || snapshot.title || 'RPG Maker MV/MZ 游戏');
    heroTitleWrap.append(el('h2', heroTitleText, 'jz-rpg-hero-title'));

    const modeBadgeText = isVxActive
      ? `VX Ace 离线存档 · ${snapshot.save_name || vx.selectedSave || '当前存档'}`
      : `${[mv.engine || snapshot.engine || 'MV/MZ', mv.engineVersion || snapshot.engine_version || ''].filter(Boolean).join(' ')} 实时内存`;
    const heroBadges = el('div', '', 'jz-rpg-status-strip');
    heroBadges.append(el('span', modeBadgeText, 'jz-rpg-engine-badge'));
    if (isReadOnly) {
      heroBadges.append(el('span', '只读预览', 'jz-badge jz-rpg-badge-warn'));
    }

    heroTop.append(heroTitleWrap, heroBadges);

    const kpiGrid = el('div', '', 'jz-rpg-hero-stats');
    const pending = snapshot.pending_transfer;
    const current = snapshot.current_location || (pending ? { map_id: pending.from_map_id } : snapshot);
    const mapText = current.map_id != null
      ? `#${current.map_id} ${current.map_name || ''}`.trim()
      : (current.map_name || '—');
    const coordText = `(${fmtVal(player.x)}, ${fmtVal(player.y)})`;

    buildKpiCard(kpiGrid, '当前地图', mapText);
    if (pending) {
      buildKpiCard(kpiGrid, '预约传送', `#${pending.map_id} ${pending.map_name || ''} (${pending.x}, ${pending.y})`);
    }
    buildKpiCard(kpiGrid, '当前坐标', coordText);

    if (isVxActive) {
      const actorsList = Array.isArray(snapshot.actors) ? snapshot.actors : [];
      const partyCount = Array.isArray(snapshot.party_actor_ids)
        ? snapshot.party_actor_ids.length
        : actorsList.filter(a => a && a.in_party).length;
      buildKpiCard(kpiGrid, '队伍人数', `${partyCount} 在队 / ${actorsList.length} 角色`);
      const swOn = snapshot.switches?.on_count ?? 0;
      const varNz = snapshot.variables?.non_zero_count ?? 0;
      buildKpiCard(kpiGrid, '开关 / 变量', `${swOn} 开关 · ${varNz} 变量`);
    } else {
      if (snapshot.party_size !== undefined || snapshot.party_count !== undefined) {
        const partyNum = snapshot.party_size ?? snapshot.party_count;
        const actorTotal = snapshot.actor_count ?? (Array.isArray(snapshot.actors) ? snapshot.actors.length : null);
        const partyText = actorTotal !== null ? `${partyNum} 在队 / ${actorTotal} 角色` : `${partyNum} 人在队`;
        buildKpiCard(kpiGrid, '队伍人数', partyText);
      } else if (snapshot.scene) {
        buildKpiCard(kpiGrid, '当前场景', formatSceneName(snapshot.scene));
      } else {
        buildKpiCard(kpiGrid, '移动速度', `${currentSpeed} 档`);
      }
      const statusText = `${player.through ? '穿墙开启' : '正常碰撞'} · ${system.encounter_disabled ? '不遇敌' : '正常遇敌'}`;
      buildKpiCard(kpiGrid, '状态概览', statusText);
    }

    heroCard.append(heroTop, kpiGrid);
    root.append(heroCard);

    // --- 第 2 段：超大金币修改卡 ---
    const goldCard = el('section', '', 'jz-card jz-rpg-gold-card');
    const goldHead = el('div', '', 'jz-rpg-gold-head');
    goldHead.append(el('h3', '💰 持有金币'));

    const goldDisplay = el('div', '', 'jz-rpg-gold-display');
    goldDisplay.append(
      el('span', `${fmtGold(currentGold)} `),
      el('span', 'G', 'jz-rpg-gold-unit'),
    );
    goldHead.append(goldDisplay);
    goldCard.append(goldHead);

    if (!isReadOnly) {
      const presetRow = el('div', '', 'jz-rpg-preset-row');
      const customForm = el('div', '', 'jz-rpg-form-grid');
      const goldInput = makeField(customForm, '自定义金币', {
        type: 'number',
        min: 0,
        max: GOLD_MAX,
        value: currentGold !== undefined && currentGold !== null ? String(currentGold) : '',
        placeholder: '输入目标金币数',
        inputClass: 'jz-rpg-input-num',
      });

      const presets = Array.isArray(GOLD_PRESETS) && GOLD_PRESETS.length > 0
        ? GOLD_PRESETS
        : [
            { label: '+10万', delta: 100000 },
            { label: '+100万', delta: 1000000 },
            { label: '设为 9999万', set: 99999999 },
          ];

      for (const preset of presets) {
        makeButton(presetRow, preset.label, () => {
          if (disposed) return;
          const nextGold = computePresetGold(preset, currentGold);
          const prevGoldText = goldInput.value;
          goldInput.value = String(nextGold);
          hostApi.runTask(async () => {
            let succeeded = false;
            try {
              await commitMutation({ gold: nextGold }, `金币调整：${preset.label}`);
              succeeded = true;
            } finally {
              if (!disposed && (!succeeded || isDryRun())) {
                goldInput.value = prevGoldText;
              }
            }
          });
        });
      }

      const submitCustomGold = () => {
        if (disposed) return;
        hostApi.runTask(async () => {
          const val = parseStrictInt(goldInput.value, '金币', { min: 0, max: GOLD_MAX });
          await commitMutation({ gold: val }, `设置金币为 ${fmtGold(val)} G`);
        });
      };

      goldInput.onkeydown = ev => {
        if (ev && ev.key === 'Enter' && !ev.isComposing) {
          ev.preventDefault?.();
          submitCustomGold();
        }
      };

      makeButton(
        customForm,
        '设置金币',
        submitCustomGold,
        'jz-btn',
      );

      goldCard.append(presetRow, customForm);
    }

    root.append(goldCard);

    // --- 第 3 段：常用修改开关网格 ---
    const toggleSection = el('section', '', 'jz-card jz-stack');

    const speedHead = el('div', '', 'jz-rpg-section-head');
    const speedBadge = el('span', `当前 ${currentSpeed} 档`, 'jz-badge');
    speedHead.append(
      el('h3', '🚶 移动速度'),
      speedBadge,
    );
    toggleSection.append(speedHead);

    const speedSeg = makeSegmented(
      toggleSection,
      MOVE_SPEED_STEPS,
      currentSpeed,
      (nextRaw, segApi) => {
        if (disposed || isReadOnly) return false;
        const nextSpeed = parseStrictInt(nextRaw, '移动速度', { min: 1, max: 6 });
        const prevSpeed = currentSpeed;
        hostApi.runTask(async () => {
          let succeeded = false;
          try {
            await commitMutation({ move_speed: nextSpeed }, `移动速度设为 ${nextSpeed} 档`);
            succeeded = true;
            if (!disposed && !isDryRun()) {
              speedBadge.textContent = `当前 ${nextSpeed} 档`;
            }
          } finally {
            if (!disposed && (!succeeded || isDryRun())) {
              segApi.setValue(prevSpeed);
            }
          }
        });
        return undefined;
      },
    );
    if (isReadOnly) {
      speedSeg.setDisabled(true);
    }

    const switchHead = el('div', '', 'jz-rpg-section-head');
    switchHead.append(el('h3', '⚡ 常用修改开关'));
    toggleSection.append(switchHead);

    const toggleGrid = el('div', '', 'jz-rpg-toggle-grid');
    const allowSave = isVxActive ? !Boolean(system.save_disabled) : system.save_enabled !== false;
    const allowMenu = isVxActive ? !Boolean(system.menu_disabled) : system.menu_enabled !== false;

    const toggleSpecs = [
      {
        icon: '👻',
        title: '穿墙模式',
        desc: '无视地形障碍自由通行',
        checked: Boolean(player.through),
        label: '穿墙模式',
        buildOps: next => ({ through: next }),
      },
      {
        icon: '🛡️',
        title: '不遇敌模式',
        desc: '关闭暗雷随机遇敌',
        checked: Boolean(system.encounter_disabled),
        label: '不遇敌模式',
        buildOps: next => ({ encounter_disabled: next }),
      },
      {
        icon: '💾',
        title: '允许随时存档',
        desc: '解除剧情或迷宫禁存档限制',
        checked: allowSave,
        label: '允许随时存档',
        buildOps: next => (isVxActive ? { save_disabled: !next } : { save_enabled: next }),
      },
      {
        icon: '📋',
        title: '允许打开菜单',
        desc: '解除禁菜单限制',
        checked: allowMenu,
        label: '允许打开菜单',
        buildOps: next => (isVxActive ? { menu_disabled: !next } : { menu_enabled: next }),
      },
    ];

    if (isVxActive) {
      toggleSpecs.push({
        icon: '🔀',
        title: '允许调整编队',
        desc: '解除禁编队限制，随时调整出战顺序',
        checked: !Boolean(system.formation_disabled),
        label: '允许调整编队',
        buildOps: next => ({ formation_disabled: !next }),
      });
    }

    for (const spec of toggleSpecs) {
      makeToggleCard(toggleGrid, {
        icon: spec.icon,
        title: spec.title,
        desc: spec.desc,
        checked: spec.checked,
        disabled: isReadOnly,
        onToggle: (next, cardApi) => {
          if (disposed || isReadOnly) return false;
          const prev = !next;
          hostApi.runTask(async () => {
            let succeeded = false;
            try {
              await commitMutation(spec.buildOps(next), `${spec.label}：${next ? '开启' : '关闭'}`);
              succeeded = true;
            } finally {
              if (!disposed && (!succeeded || isDryRun())) {
                cardApi.setChecked(prev);
              }
            }
          });
          return undefined;
        },
      });
    }

    toggleSection.append(toggleGrid);
    root.append(toggleSection);

    // --- 第 4 段：一键实用工具卡（仅非只读时显示） ---
    if (!isReadOnly) {
      const toolsCard = el('section', '', 'jz-card jz-rpg-action-cards');
      if (isVxActive) {
        buildActionCard(
          toolsCard,
          '🀄 一键洗中文名',
          '从游戏数据库同步汉化角色名与称号，修复日文残留',
          () => {
            if (!currentVx()) return;
            hostApi.runTask(() => hostApi.washVxNames());
          },
        );

        buildActionCard(
          toolsCard,
          '🔇 一键静音刺耳菜单音',
          '静音光标、确定、取消与蜂鸣 4 项高频系统提示音',
          () => {
            if (!currentVx()) return;
            const updates = HARSH_SOUND_INDICES.map(index => ({ index, mute: true }));
            hostApi.runTask(() => hostApi.mutateVxSounds(updates, '一键静音刺耳菜单音'));
          },
        );

        const target = hostApi.resolveRestoreTarget();
        buildActionCard(
          toolsCard,
          '↩️ 恢复上次备份',
          target?.label || '当前游戏暂无可用备份记录',
          () => {
            if (!currentVx() || !target) return;
            hostApi.runTask(() => hostApi.restoreVxBackup(target.paths));
          },
          !target,
        );
      } else {
        buildActionCard(
          toolsCard,
          '💚 全队一键满血满蓝恢复',
          '立即恢复全队 HP / MP 并清除战斗异常状态',
          () => {
            if (disposed) return;
            hostApi.runTask(() => hostApi.mutateMv({ recover_all: true }, '全队满状态恢复'));
          },
        );
      }
      root.append(toolsCard);

      // 干跑预演模式柔和提示
      if (isDryRun()) {
        const hint = el(
          'p',
          '当前处于干跑预演模式：点击按钮仅预演不落盘。',
          'jz-rpg-notice',
        );
        hint.setAttribute('role', 'status');
        root.append(hint);
      }
    }
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    resetContainer(root);
  }

  render();

  return {
    root,
    render,
    dispose,
  };
}
