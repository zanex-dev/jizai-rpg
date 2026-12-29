// RPG Studio 玩家四大核心子视图（物品与装备 / 角色与队伍 / 地图与对比 / 高级与开关）
// 纯 DOM 构造，零动态脚本与内联样式，所有接口请求经由主壳 hostApi 注入调用

import {
  el,
  makeButton,
  makeSelect,
  fillSelect,
  makeField,
  makeTable,
  makeEmpty,
  makeToggleCard,
  makeSegmented,
  fmtVal,
  parseStrictInt,
  normalizeList,
  unwrapSection,
  buildMapTreeRows,
  SOUND_ZH_LABELS,
  HARSH_SOUND_INDICES,
  INV_KIND_LABELS,
} from './rpg_dom.js';

const PAGE_SIZE = 100;

const DIFF_PLAYER_LABELS = Object.freeze({
  x: '玩家 X 坐标',
  y: '玩家 Y 坐标',
  move_speed: '移动速度',
  through: '穿墙模式',
});

const DIFF_SYSTEM_LABELS = Object.freeze({
  encounter_disabled: '禁止遇敌',
  save_disabled: '禁止存档',
  menu_disabled: '禁止菜单',
  formation_disabled: '禁止编队',
});

function isEffectiveDryRun(hostApi, res) {
  if (res && typeof res === 'object' && res.dry_run !== undefined) {
    return Boolean(res.dry_run);
  }
  return Boolean(hostApi.isDryRunMode?.());
}

function fmtBytes(rawSize) {
  const n = Number(rawSize);
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MiB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${Math.trunc(n)} B`;
}

function fmtBackupTime(item) {
  if (!item || typeof item !== 'object') return '—';
  const raw = item.mtime ?? item.timestamp ?? item.created_at ?? item.time;
  if (raw === undefined || raw === null || raw === '') return '—';
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    const ms = raw > 1e12 ? raw : raw * 1000;
    return new Date(ms).toLocaleString();
  }
  return String(raw).replace('T', ' ');
}

function resolveBackupScope(item) {
  const raw = String(item?.scope ?? item?.kind ?? item?.category ?? '').toLowerCase();
  if (raw === 'save' || raw === 'saves') return 'save';
  if (raw === 'data' || raw === 'database' || raw === 'system') return 'data';
  const rel = String(item?.backup_rel_path ?? item?.rel_path ?? '');
  if (rel.startsWith('Save/') || rel.startsWith('_versions/')) return 'save';
  if (rel.startsWith('Data/')) return 'data';
  return raw || 'other';
}

function clearSegmentedHandlers(seg) {
  if (!seg || !Array.isArray(seg.buttons)) return;
  for (const btn of seg.buttons) {
    btn.onclick = null;
  }
}

function clearDomHandlers(node) {
  if (!node || typeof node !== 'object') return;
  if ('onclick' in node) node.onclick = null;
  if ('onchange' in node) node.onchange = null;
  if ('oninput' in node) node.oninput = null;
  if ('onkeydown' in node) node.onkeydown = null;
  const kids = node.children;
  if (kids && typeof kids.length === 'number') {
    for (let i = 0; i < kids.length; i += 1) {
      clearDomHandlers(kids[i]);
    }
  }
}

const AUTO_BACKUP_REASON_ZH = Object.freeze({
  watch: '自动守护',
  manual: '手动快照',
  pre_restore: '恢复前留底',
});

function formatAutoBackupReason(reason) {
  const key = String(reason || '').trim();
  if (!key) return '—';
  return AUTO_BACKUP_REASON_ZH[key] || key;
}

function parseStrictFiniteNumber(raw, fieldLabel, { min = 1, max = 300 } = {}) {
  const text = String(raw ?? '').trim();
  if (!text) throw new Error(`${fieldLabel} 不能为空`);
  const num = Number(text);
  if (!Number.isFinite(num) || num < min || num > max) {
    throw new Error(`${fieldLabel} 超出允许范围 [${min}, ${max}]`);
  }
  return num;
}

function formatRouteStepsZh(segments) {
  if (!Array.isArray(segments) || segments.length === 0) return '原地（0 步）';
  return segments
    .map(seg => `${String(seg?.direction || '?')}${Number(seg?.steps ?? 0)}`)
    .join(' → ');
}

function formatInteractNote(item) {
  if (!item || !Array.isArray(item.interact_from) || item.interact_from.length !== 2 || !item.facing) {
    return '';
  }
  const mode = item.interact_mode === 'counter' ? '隔柜台' : '相邻';
  return `${mode}站 (${item.interact_from[0]}, ${item.interact_from[1]}) 面朝${item.facing}`;
}

function formatTransferDest(tr) {
  if (!tr || typeof tr !== 'object') return '—';
  if (tr.variable_based) {
    return `变量传送(图V#${tr.target_map_id_var ?? '?'}, X=V#${tr.target_x_var ?? '?'}, Y=V#${tr.target_y_var ?? '?'})`;
  }
  if (tr.relay_target_map_id !== null && tr.relay_target_map_id !== undefined) {
    const nm = tr.relay_target_map_name ? ` ${tr.relay_target_map_name}` : '';
    return `#${tr.relay_target_map_id}${nm} (${tr.target_x ?? '?'}, ${tr.target_y ?? '?'}) [中继#${tr.target_map_id}/V#${tr.relay_var_id}]`;
  }
  const nm = tr.target_map_name ? ` ${tr.target_map_name}` : '';
  return `#${tr.target_map_id ?? '?'}${nm} (${tr.target_x ?? '?'}, ${tr.target_y ?? '?'})`;
}

const DOCTOR_LEVEL_ZH = Object.freeze({
  ok: '健康 (OK)',
  warn: '存在警告 (WARN)',
  critical: '高危风险 (CRITICAL)',
});

const DOCTOR_SEV_ZH = Object.freeze({
  critical: '高危',
  warn: '警告',
  info: '提示',
});

// ------------------------------------------------------------------
// 1. 物品与装备视图（当前背包 ⇄ 全物品图鉴）
// ------------------------------------------------------------------

export function createInventoryView(hostApi) {
  const { ctx } = hostApi;
  const isReadOnly = Boolean(hostApi.isReadOnly);

  let viewDisposed = false;
  let subMode = 'owned';
  let ownedKind = 'all';
  let catalogKind = 'items';

  let mvInvLoaded = false;
  let mvInvData = null;
  let mvInvGen = 0;

  let catGen = 0;
  let catalogItems = [];
  let catalogLoadedKey = '';

  let lastMode = hostApi.getMode();
  let lastVxDir = '';
  let lastMvGen = hostApi.getMvGen();

  const root = el('div', '', 'jz-stack');
  const card = el('section', '', 'jz-card jz-stack');

  const head = el('div', '', 'jz-rpg-section-head');
  head.append(el('h2', '🎒 物品与装备'));
  const badgeStrip = el('div', '', 'jz-rpg-status-strip');
  const countBadge = el('span', '0 项', 'jz-badge');
  const formatBadge = el('span', '', 'jz-badge');
  formatBadge.hidden = true;
  badgeStrip.append(countBadge, formatBadge);
  head.append(badgeStrip);

  const toolbarWrap = el('div', '', 'jz-stack');

  const modeSeg = makeSegmented(
    toolbarWrap,
    [
      ['owned', '当前背包'],
      ['catalog', '全物品图鉴（添加新物品）'],
    ],
    'owned',
    nextMode => {
      if (nextMode === subMode) return;
      subMode = nextMode;
      syncToolbarState();
      if (subMode === 'catalog') {
        renderCatalogTable();
        ensureCatalogLoaded(false);
      } else {
        renderOwnedTable();
        ensureMvInventoryLoaded();
      }
    },
  );
  modeSeg.wrap.setAttribute('aria-label', '背包与图鉴切换');

  const ownedKindSeg = makeSegmented(
    toolbarWrap,
    [
      ['all', '全部'],
      ['items', '道具'],
      ['weapons', '武器'],
      ['armors', '防具'],
    ],
    'all',
    nextKind => {
      ownedKind = nextKind;
      renderOwnedTable();
    },
  );
  ownedKindSeg.wrap.setAttribute('aria-label', '背包类别筛选');

  const catalogKindSeg = makeSegmented(
    toolbarWrap,
    [
      ['items', '道具'],
      ['weapons', '武器'],
      ['armors', '防具'],
    ],
    'items',
    nextKind => {
      if (nextKind === catalogKind) return;
      catalogKind = nextKind;
      catalogLoadedKey = '';
      catalogItems = [];
      renderCatalogTable();
      ensureCatalogLoaded(false);
    },
  );
  catalogKindSeg.wrap.setAttribute('aria-label', '图鉴类别筛选');
  catalogKindSeg.wrap.hidden = true;

  const filterBar = el('div', '', 'jz-rpg-form-grid');
  const queryInput = makeField(filterBar, '搜索名称 / ID', {
    placeholder: '输入物品名称或 ID 实时过滤',
    labelClass: 'jz-rpg-grow',
    inputClass: 'jz-rpg-input-wide',
  });

  const limitLabel = el('label', '上限');
  const limitInput = el('input', '', 'jz-rpg-input-sm');
  limitInput.type = 'number';
  limitInput.min = '1';
  limitInput.max = '1000';
  limitInput.value = '200';
  limitInput.setAttribute('aria-label', '图鉴检索上限');
  limitLabel.append(limitInput);
  limitLabel.hidden = true;
  filterBar.append(limitLabel);

  const btnSearchCatalog = makeButton(
    filterBar,
    '搜索',
    () => hostApi.runTask(() => loadCatalog(true)),
    'jz-btn',
  );
  btnSearchCatalog.hidden = true;

  const btnRefreshMvInv = makeButton(
    filterBar,
    '刷新背包',
    () => hostApi.runTask(() => loadMvInventory()),
    'jz-btn',
  );
  btnRefreshMvInv.hidden = true;

  toolbarWrap.append(filterBar);

  const bodyWrap = el('div', '', 'jz-stack');
  card.append(head, toolbarWrap, bodyWrap);
  root.append(card);

  function isGameReady() {
    const mode = hostApi.getMode();
    if (mode === 'vxace') return Boolean(hostApi.getVxState()?.loaded);
    return Boolean(hostApi.getMvState()?.connected);
  }

  function currentCatalogKey() {
    const mode = hostApi.getMode();
    if (mode === 'vxace') {
      const vx = hostApi.getVxState();
      return `vxace:${vx?.gameDir || ''}:${catalogKind}`;
    }
    return `mvmz:${hostApi.getMvGen()}:${catalogKind}`;
  }

  function syncModeAndInvalidation() {
    const mode = hostApi.getMode();
    const vxDir = String(hostApi.getVxState()?.gameDir || '');
    const mvGen = hostApi.getMvGen();
    if (mode !== lastMode || mvGen !== lastMvGen) {
      if (mvGen !== lastMvGen) {
        mvInvLoaded = false;
        mvInvData = null;
        mvInvGen++;
      }
      catalogLoadedKey = '';
      catalogItems = [];
      catGen++;
      lastMode = mode;
      lastMvGen = mvGen;
    }
    if (vxDir !== lastVxDir) {
      lastVxDir = vxDir;
      if (mode === 'vxace') {
        catalogLoadedKey = '';
        catalogItems = [];
        catGen++;
      }
    }
  }

  function syncToolbarState() {
    const mode = hostApi.getMode();
    const ready = isGameReady();
    toolbarWrap.hidden = !ready;
    if (!ready) {
      formatBadge.hidden = true;
      return;
    }
    const isCat = subMode === 'catalog';
    ownedKindSeg.wrap.hidden = isCat;
    catalogKindSeg.wrap.hidden = !isCat;
    limitLabel.hidden = !isCat;
    btnSearchCatalog.hidden = !isCat;
    btnRefreshMvInv.hidden = isCat || mode !== 'mvmz';
    queryInput.placeholder = isCat
      ? '输入名称、描述或 ID，回车或点击「搜索」查询'
      : '输入物品名称或 ID 实时过滤';
    if (isCat || mode !== 'vxace') {
      formatBadge.hidden = true;
    }
  }

  function buildOwnedCountMap(kind) {
    const map = new Map();
    const mode = hostApi.getMode();
    const inv = mode === 'vxace' ? hostApi.getVxState()?.saveData?.inventory : mvInvData;
    const list = Array.isArray(inv?.[kind]) ? inv[kind] : [];
    for (const entry of list) {
      map.set(Number(entry.id ?? 0), Number(entry.count ?? 0));
    }
    return map;
  }

  async function submitItemCount(kind, itemId, rawCount, itemName = '') {
    const count = parseStrictInt(rawCount, '物品数量', { min: 0, max: 999999 });
    const kindZh = INV_KIND_LABELS[kind] || kind;
    const label = `${kindZh} #${itemId}${itemName ? ` ${itemName}` : ''} -> ${count}`;
    const mode = hostApi.getMode();

    if (mode === 'vxace') {
      const vx = hostApi.getVxState();
      if (!vx?.loaded || !vx?.saveData) {
        throw new Error('请先加载 VX Ace 游戏目录并选择一个存档');
      }
      const res = await hostApi.mutateVx({ inventory: [{ kind, item_id: itemId, count }] }, label);
      if (viewDisposed || hostApi.isDisposed()) return;
      if (!isEffectiveDryRun(hostApi, res)) {
        if (subMode === 'catalog') renderCatalogTable();
        else renderOwnedTable();
      }
      return;
    }

    const mv = hostApi.getMvState();
    if (!mv?.connected) {
      throw new Error('请先连接 MV / MZ 实时会话');
    }
    const res = await hostApi.mutateMv({ inventory: [{ kind, item_id: itemId, count }] }, label);
    if (viewDisposed || hostApi.isDisposed()) return;
    if (!isEffectiveDryRun(hostApi, res)) {
      await loadMvInventory();
      if (subMode === 'catalog') renderCatalogTable();
    }
  }

  function renderOwnedTable() {
    bodyWrap.replaceChildren();
    const mode = hostApi.getMode();
    if (!isGameReady()) {
      countBadge.textContent = '0 项';
      formatBadge.hidden = true;
      bodyWrap.append(
        makeEmpty(
          ctx,
          mode === 'vxace' ? '尚未加载游戏目录' : '尚未连接 MV / MZ 游戏',
          mode === 'vxace'
            ? '请先在上方选择或打开 VX Ace 游戏目录并读取存档。'
            : '请先在上方连接正在运行的 MV / MZ 游戏。',
        ),
      );
      return;
    }

    let inv = null;
    if (mode === 'vxace') {
      const vx = hostApi.getVxState();
      inv = vx?.saveData?.inventory || null;
      if (!inv) {
        countBadge.textContent = '0 项';
        formatBadge.hidden = true;
        bodyWrap.append(
          makeEmpty(ctx, '尚未读取存档背包', '请在顶部选择一个 .rvdata2 存档即可查看与修改当前背包。'),
        );
        return;
      }
      const fmts = inv.formats || {};
      formatBadge.textContent = `容器：道具 ${fmts.items || '—'} · 武器 ${fmts.weapons || '—'} · 防具 ${fmts.armors || '—'}`;
      formatBadge.hidden = false;
    } else {
      formatBadge.hidden = true;
      if (!mvInvLoaded) {
        countBadge.textContent = '待加载';
        bodyWrap.append(
          makeEmpty(ctx, '正在准备实时背包', '可点击上方「刷新背包」从运行中的游戏读取当前持有物品。'),
        );
        return;
      }
      inv = mvInvData || { items: [], weapons: [], armors: [] };
    }

    const kinds = ownedKind === 'all' ? ['items', 'weapons', 'armors'] : [ownedKind];
    const allRows = [];
    for (const kind of kinds) {
      const list = Array.isArray(inv[kind]) ? inv[kind] : [];
      for (const entry of list) {
        allRows.push({
          kind,
          id: Number(entry.id ?? 0),
          name: String(entry.name || ''),
          count: Number(entry.count ?? 0),
        });
      }
    }

    const q = queryInput.value.trim().toLowerCase();
    const rows = q
      ? allRows.filter(it => String(it.id) === q || String(it.id).includes(q) || it.name.toLowerCase().includes(q))
      : allRows;

    countBadge.textContent = q ? `匹配 ${rows.length} / ${allRows.length} 项` : `共 ${allRows.length} 项`;
    if (rows.length === 0) {
      bodyWrap.append(
        makeEmpty(
          ctx,
          allRows.length === 0 ? '当前背包暂无该类物品' : '未找到匹配的持有物品',
          '可清空搜索词、切换类别，或切换到「全物品图鉴（添加新物品）」直接发放。',
        ),
      );
      return;
    }

    const headers = isReadOnly
      ? ['类别', 'ID', '名称', '当前数量']
      : ['类别', 'ID', '名称', '当前数量', '快捷修改'];
    const { tbody } = makeTable(bodyWrap, headers);

    for (const item of rows) {
      const tr = el('tr');
      tr.append(
        el('td', INV_KIND_LABELS[item.kind] || item.kind),
        el('td', String(item.id), 'jz-rpg-mono'),
        el('td', item.name || `#${item.id}`),
        el('td', String(item.count), 'jz-rpg-mono'),
      );
      if (!isReadOnly) {
        const td = el('td', '', 'jz-rpg-col-actions');
        const box = el('div', '', 'jz-rpg-row-actions');
        const qtyIn = el('input', '', 'jz-rpg-input-sm');
        qtyIn.type = 'number';
        qtyIn.min = '0';
        qtyIn.max = '999999';
        qtyIn.value = String(item.count);
        qtyIn.setAttribute('aria-label', `${item.name || item.id} 数量`);
        box.append(qtyIn);

        makeButton(
          box,
          '+10',
          () => {
            const nextVal = Math.min(999999, Number(item.count || 0) + 10);
            qtyIn.value = String(nextVal);
            hostApi.runTask(() => submitItemCount(item.kind, item.id, nextVal, item.name));
          },
          'jz-rpg-chip-btn',
        );
        makeButton(
          box,
          '99',
          () => {
            qtyIn.value = '99';
            hostApi.runTask(() => submitItemCount(item.kind, item.id, 99, item.name));
          },
          'jz-rpg-chip-btn',
        );
        makeButton(
          box,
          '清零',
          () => {
            qtyIn.value = '0';
            hostApi.runTask(() => submitItemCount(item.kind, item.id, 0, item.name));
          },
          'jz-rpg-chip-btn',
        );
        makeButton(
          box,
          '改',
          () => hostApi.runTask(() => submitItemCount(item.kind, item.id, qtyIn.value, item.name)),
          'jz-rpg-chip-btn jz-rpg-write-btn',
        );
        td.append(box);
        tr.append(td);
      }
      tbody.append(tr);
    }
  }

  function renderCatalogTable() {
    bodyWrap.replaceChildren();
    formatBadge.hidden = true;
    const mode = hostApi.getMode();
    if (!isGameReady()) {
      countBadge.textContent = '0 项';
      bodyWrap.append(
        makeEmpty(
          ctx,
          mode === 'vxace' ? '尚未加载游戏目录' : '尚未连接 MV / MZ 游戏',
          '请先加载游戏后再检索全物品图鉴。',
        ),
      );
      return;
    }

    if (catalogLoadedKey !== currentCatalogKey()) {
      countBadge.textContent = '待检索';
      bodyWrap.append(
        makeEmpty(ctx, '正在准备全物品图鉴', '可输入关键词按回车或点击「搜索」浏览道具、武器与防具数据库。'),
      );
      return;
    }

    countBadge.textContent = `图鉴 ${catalogItems.length} 项`;
    if (catalogItems.length === 0) {
      bodyWrap.append(
        makeEmpty(ctx, '未找到匹配的图鉴条目', '请更换关键词或切换道具 / 武器 / 防具类别后重试。'),
      );
      return;
    }

    const ownedMap = buildOwnedCountMap(catalogKind);
    const headers = isReadOnly
      ? ['ID', '名称', '价格', '持有', '说明']
      : ['ID', '名称', '价格', '持有', '说明', '快捷发放'];
    const { tbody } = makeTable(bodyWrap, headers);

    for (const item of catalogItems) {
      const id = Number(item.id ?? 0);
      const name = String(item.name || `#${id}`);
      const curCount = ownedMap.get(id) ?? 0;
      const tr = el('tr');
      tr.append(
        el('td', String(id), 'jz-rpg-mono'),
        el('td', name),
        el('td', fmtVal(item.price), 'jz-rpg-mono'),
        el('td', String(curCount), 'jz-rpg-mono'),
        el('td', String(item.description || '')),
      );
      if (!isReadOnly) {
        const td = el('td', '', 'jz-rpg-col-actions');
        const box = el('div', '', 'jz-rpg-row-actions');

        makeButton(
          box,
          '+1',
          () => {
            const nextVal = Math.min(999999, curCount + 1);
            hostApi.runTask(() => submitItemCount(catalogKind, id, nextVal, name));
          },
          'jz-rpg-chip-btn',
        );
        makeButton(
          box,
          '发 99',
          () => hostApi.runTask(() => submitItemCount(catalogKind, id, 99, name)),
          'jz-rpg-chip-btn',
        );

        const qtyIn = el('input', '', 'jz-rpg-input-sm');
        qtyIn.type = 'number';
        qtyIn.min = '0';
        qtyIn.max = '999999';
        qtyIn.value = '10';
        qtyIn.setAttribute('aria-label', `图鉴 ${name} 发放数量`);
        box.append(qtyIn);

        makeButton(
          box,
          '发放',
          () => hostApi.runTask(() => submitItemCount(catalogKind, id, qtyIn.value, name)),
          'jz-rpg-chip-btn jz-rpg-write-btn',
        );
        td.append(box);
        tr.append(td);
      }
      tbody.append(tr);
    }
  }

  async function loadMvInventory() {
    if (hostApi.getMode() !== 'mvmz' || !hostApi.getMvState()?.connected) return;
    const sessStamp = hostApi.getMvGen();
    const stamp = ++mvInvGen;
    const res = await hostApi.fetchMvInspect({ section: 'inventory' });
    if (viewDisposed || hostApi.isDisposed() || sessStamp !== hostApi.getMvGen() || stamp !== mvInvGen) {
      return;
    }
    const inv = unwrapSection(res, 'inventory') || {};
    mvInvData = {
      items: Array.isArray(inv.items) ? inv.items : [],
      weapons: Array.isArray(inv.weapons) ? inv.weapons : [],
      armors: Array.isArray(inv.armors) ? inv.armors : [],
    };
    mvInvLoaded = true;
    if (subMode === 'owned') renderOwnedTable();
    else renderCatalogTable();
  }

  async function loadCatalog(force = false) {
    if (!isGameReady()) return;
    const key = currentCatalogKey();
    if (!force && catalogLoadedKey === key) return;

    const mode = hostApi.getMode();
    const vxStamp = hostApi.getVxGen();
    const mvStamp = hostApi.getMvGen();
    const stamp = ++catGen;
    const limit = parseStrictInt(limitInput.value || '200', '图鉴上限', { min: 1, max: 1000 });
    const q = queryInput.value.trim();

    let res;
    if (mode === 'vxace') {
      res = await hostApi.fetchVxDatabase({ kind: catalogKind, q, limit });
      if (viewDisposed || hostApi.isDisposed() || hostApi.getMode() !== 'vxace' || vxStamp !== hostApi.getVxGen() || stamp !== catGen) {
        return;
      }
      catalogItems = normalizeList(res, catalogKind);
    } else {
      res = await hostApi.fetchMvInspect({ section: 'catalog', kind: catalogKind, q, limit });
      if (viewDisposed || hostApi.isDisposed() || hostApi.getMode() !== 'mvmz' || mvStamp !== hostApi.getMvGen() || stamp !== catGen) {
        return;
      }
      catalogItems = normalizeList(unwrapSection(res, 'catalog'), 'items');
    }

    catalogLoadedKey = key;
    if (subMode === 'catalog') renderCatalogTable();
  }

  function ensureMvInventoryLoaded() {
    if (hostApi.getMode() === 'mvmz' && hostApi.getMvState()?.connected && !mvInvLoaded) {
      hostApi.runTask(() => loadMvInventory());
    }
  }

  function ensureCatalogLoaded(force = false) {
    if (!isGameReady()) return;
    if (force || catalogLoadedKey !== currentCatalogKey()) {
      hostApi.runTask(() => loadCatalog(force));
    }
  }

  queryInput.oninput = () => {
    if (subMode === 'owned') renderOwnedTable();
  };

  queryInput.onkeydown = ev => {
    if (subMode === 'catalog' && ev && ev.key === 'Enter') {
      hostApi.runTask(() => loadCatalog(true));
    }
  };

  function render() {
    if (viewDisposed || hostApi.isDisposed()) return;
    syncModeAndInvalidation();
    syncToolbarState();
    if (subMode === 'catalog') renderCatalogTable();
    else renderOwnedTable();
  }

  function onTabEnter() {
    if (viewDisposed || hostApi.isDisposed()) return;
    render();
    ensureMvInventoryLoaded();
    if (subMode === 'catalog') ensureCatalogLoaded(false);
  }

  function reset() {
    mvInvGen++;
    catGen++;
    mvInvLoaded = false;
    mvInvData = null;
    catalogItems = [];
    catalogLoadedKey = '';
    queryInput.value = '';
    if (!viewDisposed && !hostApi.isDisposed()) render();
  }

  function dispose() {
    viewDisposed = true;
    mvInvGen++;
    catGen++;
    mvInvData = null;
    catalogItems = [];
    queryInput.oninput = null;
    queryInput.onkeydown = null;
    btnSearchCatalog.onclick = null;
    btnRefreshMvInv.onclick = null;
    clearSegmentedHandlers(modeSeg);
    clearSegmentedHandlers(ownedKindSeg);
    clearSegmentedHandlers(catalogKindSeg);
    root.replaceChildren();
  }

  return { root, render, onTabEnter, reset, dispose };
}

// ------------------------------------------------------------------
// 2. 角色与队伍视图（在队置顶高亮 + 行内 Lv99 / 满状态 / 保存）
// ------------------------------------------------------------------

export function createActorsView(hostApi) {
  const { ctx } = hostApi;
  const isReadOnly = Boolean(hostApi.isReadOnly);

  let viewDisposed = false;
  let mvActorsLoaded = false;
  let mvActorsList = [];
  let mvActGen = 0;
  let lastMvGen = hostApi.getMvGen();

  const root = el('div', '', 'jz-stack');
  const card = el('section', '', 'jz-card jz-stack');

  const head = el('div', '', 'jz-rpg-section-head');
  const headLeft = el('div', '', 'jz-rpg-status-strip');
  headLeft.append(el('h2', '👥 角色与队伍'));
  const countBadge = el('span', '0 名角色', 'jz-badge');
  headLeft.append(countBadge);

  const headActions = el('div', '', 'jz-rpg-actions');
  let btnWashNames = null;
  let btnRecoverAll = null;
  if (!isReadOnly) {
    btnWashNames = makeButton(
      headActions,
      '🀄 一键洗中文名',
      () => hostApi.runTask(() => hostApi.washVxNames()),
      'jz-btn',
    );
    btnRecoverAll = makeButton(
      headActions,
      '💚 全队满状态恢复',
      () => hostApi.runTask(async () => {
        const res = await hostApi.mutateMv({ recover_all: true }, '全队满状态恢复');
        if (!viewDisposed && !hostApi.isDisposed() && !isEffectiveDryRun(hostApi, res)) {
          await loadMvActors();
        }
      }),
      'jz-btn',
    );
  }
  const btnRefreshMvActors = makeButton(
    headActions,
    '刷新角色',
    () => hostApi.runTask(() => loadMvActors()),
  );

  head.append(headLeft, headActions);

  const filterBar = el('div', '', 'jz-rpg-form-grid');
  const queryInput = makeField(filterBar, '搜索角色名 / 称号 / ID', {
    placeholder: '实时按姓名、称号或 ID 过滤',
    labelClass: 'jz-rpg-grow',
    inputClass: 'jz-rpg-input-wide',
  });
  const onlyPartyChk = makeField(filterBar, '仅看在队角色', { type: 'checkbox' });

  const bodyWrap = el('div', '', 'jz-stack');
  card.append(head, filterBar, bodyWrap);
  root.append(card);

  async function loadMvActors() {
    if (hostApi.getMode() !== 'mvmz' || !hostApi.getMvState()?.connected) return;
    const sessStamp = hostApi.getMvGen();
    const stamp = ++mvActGen;
    const res = await hostApi.fetchMvInspect({ section: 'actors' });
    if (viewDisposed || hostApi.isDisposed() || sessStamp !== hostApi.getMvGen() || stamp !== mvActGen) {
      return;
    }
    mvActorsList = normalizeList(unwrapSection(res, 'actors'), 'actors');
    mvActorsLoaded = true;
    render();
  }

  function syncToolbarVisibility() {
    const mode = hostApi.getMode();
    const isVx = mode === 'vxace';
    const ready = isVx ? Boolean(hostApi.getVxState()?.loaded) : Boolean(hostApi.getMvState()?.connected);
    filterBar.hidden = !ready;
    if (btnWashNames) btnWashNames.hidden = !isVx || !ready;
    if (btnRecoverAll) btnRecoverAll.hidden = isVx || !ready;
    btnRefreshMvActors.hidden = isVx || !ready;
  }

  function render() {
    if (viewDisposed || hostApi.isDisposed()) return;
    const mvGen = hostApi.getMvGen();
    if (mvGen !== lastMvGen) {
      lastMvGen = mvGen;
      mvActorsLoaded = false;
      mvActorsList = [];
      mvActGen++;
    }

    syncToolbarVisibility();
    bodyWrap.replaceChildren();

    const mode = hostApi.getMode();
    let actors = null;
    if (mode === 'vxace') {
      const vx = hostApi.getVxState();
      if (!vx?.loaded) {
        countBadge.textContent = '0 名角色';
        bodyWrap.append(makeEmpty(ctx, '尚未加载游戏目录', '请先在上方打开 VX Ace 游戏目录并选择存档。'));
        return;
      }
      if (!vx?.saveData) {
        countBadge.textContent = '0 名角色';
        bodyWrap.append(makeEmpty(ctx, '尚未读取存档角色', '请在顶部选择一个 .rvdata2 存档即可查看与编辑角色。'));
        return;
      }
      actors = Array.isArray(vx.saveData.actors) ? vx.saveData.actors : [];
    } else {
      const mv = hostApi.getMvState();
      if (!mv?.connected) {
        countBadge.textContent = '0 名角色';
        bodyWrap.append(makeEmpty(ctx, '尚未连接 MV / MZ 游戏', '请先连接正在运行的 MV / MZ 游戏再查看实时角色状态。'));
        return;
      }
      if (!mvActorsLoaded) {
        countBadge.textContent = '待加载';
        bodyWrap.append(makeEmpty(ctx, '正在准备实时角色', '点击上方「刷新角色」可从运行中的游戏读取角色与队伍。'));
        return;
      }
      actors = mvActorsList;
    }

    if (actors.length === 0) {
      countBadge.textContent = '0 名角色';
      bodyWrap.append(makeEmpty(ctx, '暂无角色数据', '请确保游戏已进入有效存档或局内场景后重试。'));
      return;
    }

    const q = queryInput.value.trim().toLowerCase();
    const onlyParty = Boolean(onlyPartyChk.checked);
    const filtered = actors.filter(actor => {
      if (onlyParty && !actor.in_party) return false;
      if (!q) return true;
      const aid = String(actor.actor_id ?? actor.id ?? '');
      const nm = String(actor.name || '').toLowerCase();
      const nk = String(actor.nickname || '').toLowerCase();
      return aid === q || aid.includes(q) || nm.includes(q) || nk.includes(q);
    });

    // 在队角色永远排在最前面，再按角色 ID 升序
    const sorted = [...filtered].sort((a, b) => {
      const pa = a.in_party ? 0 : 1;
      const pb = b.in_party ? 0 : 1;
      if (pa !== pb) return pa - pb;
      return Number(a.actor_id ?? a.id ?? 0) - Number(b.actor_id ?? b.id ?? 0);
    });

    const partyTotal = actors.filter(a => a.in_party).length;
    countBadge.textContent = q || onlyParty
      ? `显示 ${sorted.length} / ${actors.length} 名（${partyTotal} 在队）`
      : `共 ${actors.length} 名（${partyTotal} 在队）`;

    if (sorted.length === 0) {
      bodyWrap.append(makeEmpty(ctx, '当前筛选下无匹配角色', '可清空搜索词或取消勾选「仅看在队角色」。'));
      return;
    }

    const headers = isReadOnly
      ? ['ID', '队伍', '角色名', '称号', '等级', 'HP', 'MP']
      : ['ID', '队伍', '角色名', '称号', '等级', 'HP', 'MP', '快捷操作'];
    const { tbody } = makeTable(bodyWrap, headers);

    for (const actor of sorted) {
      const aid = Number(actor.actor_id ?? actor.id ?? 0);
      const isParty = Boolean(actor.in_party);
      const lvlDetailText = actor.level_detail && typeof actor.level_detail === 'object'
        ? '多维等级：' + Object.entries(actor.level_detail).map(([k, v]) => `${k} ${v}`).join(' · ')
        : '';

      const tr = el('tr');
      if (isParty) tr.classList.add('jz-rpg-row-party');

      const partyTd = el('td');
      partyTd.append(
        el('span', isParty ? '在队' : '候补', isParty ? 'jz-badge jz-rpg-badge-on' : 'jz-badge jz-rpg-badge-off'),
      );
      tr.append(el('td', String(aid), 'jz-rpg-mono'), partyTd);

      if (isReadOnly) {
        const lvlTd = el('td', fmtVal(actor.level), 'jz-rpg-mono');
        if (lvlDetailText) lvlTd.title = lvlDetailText;
        const hpText = mode === 'mvmz' ? `${actor.hp ?? 0} / ${actor.mhp ?? 0}` : fmtVal(actor.hp);
        const mpText = mode === 'mvmz' ? `${actor.mp ?? 0} / ${actor.mmp ?? 0}` : fmtVal(actor.mp);
        tr.append(
          el('td', String(actor.name || '')),
          el('td', String(actor.nickname || '')),
          lvlTd,
          el('td', hpText, 'jz-rpg-mono'),
          el('td', mpText, 'jz-rpg-mono'),
        );
        tbody.append(tr);
        continue;
      }

      let nameIn = null;
      let nickIn = null;
      if (mode === 'vxace') {
        nameIn = el('input', '', 'jz-rpg-input-text');
        nameIn.value = String(actor.name || '');
        nameIn.setAttribute('aria-label', `角色 ${aid} 名称`);
        const nameTd = el('td');
        nameTd.append(nameIn);

        nickIn = el('input', '', 'jz-rpg-input-text');
        nickIn.value = String(actor.nickname || '');
        nickIn.setAttribute('aria-label', `角色 ${aid} 称号`);
        const nickTd = el('td');
        nickTd.append(nickIn);

        tr.append(nameTd, nickTd);
      } else {
        tr.append(el('td', String(actor.name || '')), el('td', String(actor.nickname || '')));
      }

      const lvlIn = el('input', '', 'jz-rpg-input-sm');
      lvlIn.type = 'number';
      lvlIn.min = '1';
      lvlIn.max = '999';
      lvlIn.value = actor.level !== null && actor.level !== undefined ? String(actor.level) : '';
      lvlIn.setAttribute('aria-label', `角色 ${aid} 等级`);
      const lvlTd = el('td');
      if (lvlDetailText) {
        lvlTd.title = lvlDetailText;
        lvlIn.title = lvlDetailText;
      }
      lvlTd.append(lvlIn);

      const hpIn = el('input', '', 'jz-rpg-input-sm');
      hpIn.type = 'number';
      hpIn.min = '0';
      hpIn.value = actor.hp !== null && actor.hp !== undefined ? String(actor.hp) : '';
      hpIn.setAttribute('aria-label', `角色 ${aid} HP`);
      const hpTd = el('td');
      if (mode === 'mvmz') {
        const hpBox = el('div', '', 'jz-rpg-row-actions');
        hpBox.append(hpIn, el('span', `/ ${actor.mhp ?? 0}`, 'jz-muted jz-rpg-mono'));
        hpTd.append(hpBox);
      } else {
        hpTd.append(hpIn);
      }

      const mpIn = el('input', '', 'jz-rpg-input-sm');
      mpIn.type = 'number';
      mpIn.min = '0';
      mpIn.value = actor.mp !== null && actor.mp !== undefined ? String(actor.mp) : '';
      mpIn.setAttribute('aria-label', `角色 ${aid} MP`);
      const mpTd = el('td');
      if (mode === 'mvmz') {
        const mpBox = el('div', '', 'jz-rpg-row-actions');
        mpBox.append(mpIn, el('span', `/ ${actor.mmp ?? 0}`, 'jz-muted jz-rpg-mono'));
        mpTd.append(mpBox);
      } else {
        mpTd.append(mpIn);
      }

      tr.append(lvlTd, hpTd, mpTd);

      const actTd = el('td', '', 'jz-rpg-col-actions');
      const box = el('div', '', 'jz-rpg-row-actions');

      makeButton(
        box,
        'Lv99',
        () => hostApi.runTask(async () => {
          lvlIn.value = '99';
          if (mode === 'vxace') {
            await hostApi.mutateVx({ actors: [{ actor_id: aid, level: 99 }] }, `角色 #${aid} 升至 Lv99`);
          } else {
            const res = await hostApi.mutateMv({ actors: [{ actor_id: aid, level: 99 }] }, `角色 #${aid} 升至 Lv99`);
            if (!viewDisposed && !hostApi.isDisposed() && !isEffectiveDryRun(hostApi, res)) {
              await loadMvActors();
            }
          }
        }),
        'jz-rpg-chip-btn',
      );

      if (mode === 'mvmz') {
        makeButton(
          box,
          '满状态',
          () => hostApi.runTask(async () => {
            const fullHp = Math.max(0, Number(actor.mhp ?? actor.hp ?? 0));
            const fullMp = Math.max(0, Number(actor.mmp ?? actor.mp ?? 0));
            hpIn.value = String(fullHp);
            mpIn.value = String(fullMp);
            const res = await hostApi.mutateMv(
              { actors: [{ actor_id: aid, hp: fullHp, mp: fullMp }] },
              `角色 #${aid} 满状态恢复`,
            );
            if (!viewDisposed && !hostApi.isDisposed() && !isEffectiveDryRun(hostApi, res)) {
              await loadMvActors();
            }
          }),
          'jz-rpg-chip-btn',
        );
      }

      makeButton(
        box,
        '保存',
        () => hostApi.runTask(async () => {
          if (mode === 'vxace') {
            const op = { actor_id: aid };
            let changedFields = 0;
            if (nameIn && nameIn.value !== String(actor.name || '')) {
              op.name = nameIn.value;
              changedFields += 1;
            }
            if (nickIn && nickIn.value !== String(actor.nickname || '')) {
              op.nickname = nickIn.value;
              changedFields += 1;
            }
            if (lvlIn.value.trim() !== '') {
              const nextLvl = parseStrictInt(lvlIn.value, '等级', { min: 1, max: 999 });
              if (actor.level === null || actor.level === undefined || nextLvl !== Number(actor.level)) {
                op.level = nextLvl;
                changedFields += 1;
              }
            }
            if (hpIn.value.trim() !== '') {
              const nextHp = parseStrictInt(hpIn.value, 'HP', { min: 0, max: 999999999 });
              if (actor.hp === null || actor.hp === undefined || nextHp !== Number(actor.hp)) {
                op.hp = nextHp;
                changedFields += 1;
              }
            }
            if (mpIn.value.trim() !== '') {
              const nextMp = parseStrictInt(mpIn.value, 'MP', { min: 0, max: 999999999 });
              if (actor.mp === null || actor.mp === undefined || nextMp !== Number(actor.mp)) {
                op.mp = nextMp;
                changedFields += 1;
              }
            }
            if (changedFields === 0) {
              hostApi.setNotice('未修改任何属性');
              return;
            }
            await hostApi.mutateVx({ actors: [op] }, `保存角色 #${aid}`);
          } else {
            const op = { actor_id: aid };
            let changedFields = 0;
            if (lvlIn.value.trim() !== '') {
              const nextLvl = parseStrictInt(lvlIn.value, '等级', { min: 1, max: 999 });
              if (actor.level === null || actor.level === undefined || nextLvl !== Number(actor.level)) {
                op.level = nextLvl;
                changedFields += 1;
              }
            }
            if (hpIn.value.trim() !== '') {
              const nextHp = parseStrictInt(hpIn.value, 'HP', { min: 0, max: 999999999 });
              if (actor.hp === null || actor.hp === undefined || nextHp !== Number(actor.hp)) {
                op.hp = nextHp;
                changedFields += 1;
              }
            }
            if (mpIn.value.trim() !== '') {
              const nextMp = parseStrictInt(mpIn.value, 'MP', { min: 0, max: 999999999 });
              if (actor.mp === null || actor.mp === undefined || nextMp !== Number(actor.mp)) {
                op.mp = nextMp;
                changedFields += 1;
              }
            }
            if (changedFields === 0) {
              hostApi.setNotice('未修改任何属性');
              return;
            }
            const res = await hostApi.mutateMv({ actors: [op] }, `保存角色 #${aid}`);
            if (!viewDisposed && !hostApi.isDisposed() && !isEffectiveDryRun(hostApi, res)) {
              await loadMvActors();
            }
          }
        }),
        'jz-rpg-chip-btn jz-rpg-write-btn',
      );

      actTd.append(box);
      tr.append(actTd);
      tbody.append(tr);
    }
  }

  queryInput.oninput = render;
  onlyPartyChk.onchange = render;

  function onTabEnter() {
    if (viewDisposed || hostApi.isDisposed()) return;
    render();
    if (hostApi.getMode() === 'mvmz' && hostApi.getMvState()?.connected && !mvActorsLoaded) {
      hostApi.runTask(() => loadMvActors());
    }
  }

  function reset() {
    mvActGen++;
    mvActorsLoaded = false;
    mvActorsList = [];
    queryInput.value = '';
    onlyPartyChk.checked = false;
    if (!viewDisposed && !hostApi.isDisposed()) render();
  }

  function dispose() {
    viewDisposed = true;
    mvActGen++;
    mvActorsList = [];
    queryInput.oninput = null;
    onlyPartyChk.onchange = null;
    if (btnWashNames) btnWashNames.onclick = null;
    if (btnRecoverAll) btnRecoverAll.onclick = null;
    btnRefreshMvActors.onclick = null;
    root.replaceChildren();
  }

  return { root, render, onTabEnter, reset, dispose };
}

// ------------------------------------------------------------------
// 3. 地图与对比视图（地图树秒搜 + 一键传送 + VX Ace 双存档 Diff）
// ------------------------------------------------------------------

export function createMapDiffView(hostApi) {
  const { ctx } = hostApi;
  const isReadOnly = Boolean(hostApi.isReadOnly);
  const hasVxLive = Boolean(hostApi.hasVxLiveSupport?.());
  const hasVxMapRoutes = Boolean(hostApi.hasVxMapRoutesSupport?.());
  const hasVxScout = Boolean(hostApi.hasVxScoutSupport?.());
  const hasVxRadar = Boolean(hostApi.hasVxRadarSupport?.());

  let viewDisposed = false;
  let mapGen = 0;
  let diffGen = 0;
  let radarGen = 0;
  let cachedMaps = [];
  let mapsLoadedKey = '';
  let lastLocKey = '';
  let lastSavesKey = '';
  let lastRadarLocKey = '';
  let lastRadarSavesKey = '';

  const root = el('div', '', 'jz-stack');

  // --- 卡片一：地图探索与一键传送 ---
  const mapCard = el('section', '', 'jz-card jz-stack');
  const mapHead = el('div', '', 'jz-rpg-section-head');
  mapHead.append(el('h2', '🗺️ 地图探索与一键传送'));
  const mapBadges = el('div', '', 'jz-rpg-status-strip');
  const curLocBadge = el('span', '当前位置：—', 'jz-badge');
  const mapCountBadge = el('span', '0 张地图', 'jz-badge');
  mapBadges.append(curLocBadge, mapCountBadge);
  mapHead.append(mapBadges);

  const mapControlsWrap = el('div', '', 'jz-stack');
  const tpBar = el('div', '', 'jz-rpg-form-grid');
  const tpMapIn = makeField(tpBar, '目标地图 ID', { type: 'number', min: 1, inputClass: 'jz-rpg-input-num' });
  const tpXIn = makeField(tpBar, 'X 坐标', { type: 'number', min: 0, value: '1', inputClass: 'jz-rpg-input-sm' });
  const tpYIn = makeField(tpBar, 'Y 坐标', { type: 'number', min: 0, value: '1', inputClass: 'jz-rpg-input-sm' });

  let btnTeleport = null;
  if (!isReadOnly) {
    btnTeleport = makeButton(
      tpBar,
      '立即传送',
      () => hostApi.runTask(() => submitTeleportFromInputs()),
      'jz-rpg-write-btn',
    );
  }
  const btnRefreshMaps = makeButton(
    tpBar,
    '刷新地图',
    () => hostApi.runTask(() => loadMaps(true)),
    'jz-btn',
  );

  const mapSearchBar = el('div', '', 'jz-rpg-form-grid');
  const mapQueryIn = makeField(mapSearchBar, '筛选地图', {
    placeholder: '输入中文地图名或 ID 实时过滤',
    labelClass: 'jz-rpg-grow',
    inputClass: 'jz-rpg-input-wide',
  });
  mapControlsWrap.append(tpBar, mapSearchBar);

  const mapBodyWrap = el('div', '', 'jz-stack');
  mapCard.append(mapHead, mapControlsWrap, mapBodyWrap);

  // --- 卡片二：双存档差异对比 (Diff，仅 VX Ace) ---
  const diffCard = el('section', '', 'jz-card jz-stack');
  diffCard.append(el('h2', '⚖️ 双存档差异对比 (Diff)'));
  const diffForm = el('div', '', 'jz-rpg-form-grid');
  const diffALabel = el('label', '存档 A（基准）');
  const diffASel = makeSelect(diffALabel, '存档 A', [['', '选择基准存档']]);
  const diffBLabel = el('label', '存档 B（目标）');
  const diffBSel = makeSelect(diffBLabel, '存档 B', [['', '选择目标存档']]);
  diffForm.append(diffALabel, diffBLabel);
  const btnRunDiff = makeButton(
    diffForm,
    '一键对比差异',
    () => hostApi.runTask(() => runVxDiff()),
    'jz-btn',
  );
  const diffWrap = el('div', '', 'jz-stack');
  diffWrap.append(
    makeEmpty(ctx, '尚未执行存档对比', '选择存档 A 与存档 B 后点击「一键对比差异」，查看金币、开关、变量与背包变动。'),
  );
  diffCard.append(diffForm, diffWrap);

  // --- 卡片三：VX Ace 实时雷达 · 攻略寻路 & 事件侦察（仅 VX Ace 且后端声明能力时显示） ---
  const radarCard = el('section', '', 'jz-card jz-stack jz-rpg-radar-card');
  radarCard.hidden = true;
  const radarHead = el('div', '', 'jz-rpg-section-head');
  const radarHeadLeft = el('div', '', 'jz-rpg-status-strip');
  radarHeadLeft.append(el('h2', '🧭 实时雷达 · 攻略寻路 & 事件侦察'));
  const radarSourceBadge = el('span', '待扫描', 'jz-badge');
  radarHeadLeft.append(radarSourceBadge);

  const radarHeadActions = el('div', '', 'jz-rpg-actions');
  let btnRadarLive = null;
  if (hasVxLive) {
    btnRadarLive = makeButton(
      radarHeadActions,
      '📡 实时定位并扫描',
      () => hostApi.runTask(() => runRadarWithLive()),
      'jz-btn',
    );
  }
  const btnRadarScan = makeButton(
    radarHeadActions,
    '🧭 寻路与侦察',
    () => hostApi.runTask(() => runRadarScan()),
    'jz-btn',
  );
  radarHead.append(radarHeadLeft, radarHeadActions);

  const radarForm = el('div', '', 'jz-rpg-form-grid');
  const radarMapIn = makeField(radarForm, '地图 ID', {
    type: 'number',
    min: 1,
    max: 9999,
    value: '1',
    inputClass: 'jz-rpg-input-sm',
    ariaLabel: '雷达地图 ID',
  });
  const radarXIn = makeField(radarForm, '起点 X', {
    type: 'number',
    min: 0,
    max: 9999,
    value: '0',
    inputClass: 'jz-rpg-input-sm',
    ariaLabel: '雷达起点 X',
  });
  const radarYIn = makeField(radarForm, '起点 Y', {
    type: 'number',
    min: 0,
    max: 9999,
    value: '0',
    inputClass: 'jz-rpg-input-sm',
    ariaLabel: '雷达起点 Y',
  });
  const radarDepthLbl = el('label', '侦察跳数');
  const radarDepthSel = makeSelect(
    radarDepthLbl,
    '雷达侦察跳数',
    [
      ['0', '0（仅当前图）'],
      ['1', '1（含 1 跳出口）'],
      ['2', '2（含 2 跳出口）'],
      ['3', '3（含 3 跳出口）'],
    ],
    '1',
  );
  const radarSaveLbl = el('label', '条件存档');
  const radarSaveSel = makeSelect(
    radarSaveLbl,
    '雷达条件评估存档',
    [['auto', '自动选用最新存档'], ['', '不联动存档']],
    'auto',
  );
  radarForm.append(radarDepthLbl, radarSaveLbl);

  const radarQueryRow = el('div', '', 'jz-rpg-form-grid');
  const radarQueryIn = makeField(radarQueryRow, '事件关键词过滤', {
    placeholder: '可选：输入地图名 / NPC / 对话 / 宝箱关键词（逗号分隔多个）',
    labelClass: 'jz-rpg-grow',
    inputClass: 'jz-rpg-input-wide',
    ariaLabel: '雷达事件关键词',
  });
  const radarLiveStrip = el('div', '', 'jz-rpg-status-strip');
  radarLiveStrip.hidden = true;
  const radarFocusBox = el('div', '', 'jz-rpg-radar-route-box');
  radarFocusBox.hidden = true;
  const radarRoutesWrap = el('div', '', 'jz-stack');
  const radarScoutWrap = el('div', '', 'jz-stack');
  radarRoutesWrap.append(
    makeEmpty(
      ctx,
      '尚未启动攻略雷达',
      hasVxLive
        ? '点击「📡 实时定位并扫描」自动抓取运行中游戏坐标，或填写地图坐标后点击「🧭 寻路与侦察」。'
        : '填写地图 ID 与起点坐标后点击「🧭 寻路与侦察」，获取传送门走法路线与事件前置条件。',
    ),
  );

  radarCard.append(
    radarHead,
    radarForm,
    radarQueryRow,
    radarLiveStrip,
    radarFocusBox,
    radarRoutesWrap,
    radarScoutWrap,
  );

  root.append(mapCard, radarCard, diffCard);

  function isGameReady() {
    const mode = hostApi.getMode();
    if (mode === 'vxace') return Boolean(hostApi.getVxState()?.loaded);
    return Boolean(hostApi.getMvState()?.connected);
  }

  function currentMapsKey() {
    const mode = hostApi.getMode();
    if (mode === 'vxace') return `vxace:${hostApi.getVxState()?.gameDir || ''}`;
    return `mvmz:${hostApi.getMvGen()}`;
  }

  function locationLabel(target) {
    return target ? `#${target.map_id} ${target.map_name || ''} (${target.x}, ${target.y})` : '无';
  }

  function getCurrentLocation() {
    const mode = hostApi.getMode();
    if (mode === 'vxace') {
      const s = hostApi.getVxState()?.saveData;
      const pending = s?.pending_transfer;
      const current = s?.current_location || (pending ? { map_id: pending.from_map_id } : s);
      return {
        pending,
        mapId: current?.map_id ?? null,
        mapName: String(current?.map_name || ''),
        x: s?.player?.x ?? null,
        y: s?.player?.y ?? null,
        key: `vx:${hostApi.getVxGen()}:${s?.save_name || ''}:${current?.map_id ?? ''}:${s?.player?.x ?? ''}:${s?.player?.y ?? ''}`,
      };
    }
    const ov = hostApi.getMvState()?.overview;
    return {
      mapId: ov?.map_id ?? null,
      mapName: String(ov?.map_name || ''),
      x: ov?.player?.x ?? null,
      y: ov?.player?.y ?? null,
      key: `mv:${hostApi.getMvGen()}:${ov?.map_id ?? ''}:${ov?.player?.x ?? ''}:${ov?.player?.y ?? ''}`,
    };
  }

  function syncLocationInputs() {
    const loc = getCurrentLocation();
    if (loc.mapId !== null && loc.mapId !== undefined) {
      const coords = loc.x !== null && loc.y !== null ? ` (${loc.x}, ${loc.y})` : '';
      curLocBadge.textContent = `当前：#${loc.mapId} ${loc.mapName}${coords}`.trim();
    } else {
      curLocBadge.textContent = '当前位置：—';
    }
    if (loc.pending) curLocBadge.textContent += ` · 预约传送：${locationLabel(loc.pending)}`;
    if (loc.key !== lastLocKey) {
      lastLocKey = loc.key;
      if (loc.mapId !== null && loc.mapId !== undefined) tpMapIn.value = String(loc.mapId);
      if (loc.x !== null && loc.x !== undefined) tpXIn.value = String(loc.x);
      if (loc.y !== null && loc.y !== undefined) tpYIn.value = String(loc.y);
    }
  }

  function syncDiffSelectors() {
    const vx = hostApi.getVxState();
    const saves = (Array.isArray(vx?.saves) ? vx.saves : [])
      .map(item => (typeof item === 'string' ? item : String(item?.name || '')))
      .filter(Boolean);
    const key = `${vx?.gameDir || ''}::${saves.join('\n')}`;
    if (key === lastSavesKey) return;
    lastSavesKey = key;

    const prevA = diffASel.value;
    const prevB = diffBSel.value;
    const targetA = saves.includes(prevA) ? prevA : (saves[0] || '');
    const targetB = saves.includes(prevB) ? prevB : (saves[1] || saves[0] || '');
    fillSelect(diffASel, [['', '选择基准存档'], ...saves.map(n => [n, n])], targetA);
    fillSelect(diffBSel, [['', '选择目标存档'], ...saves.map(n => [n, n])], targetB);
  }

  function syncRadarInputs() {
    if (!hasVxRadar || hostApi.getMode() !== 'vxace') return;
    const vx = hostApi.getVxState();
    const saves = (Array.isArray(vx?.saves) ? vx.saves : [])
      .map(item => (typeof item === 'string' ? item : String(item?.name || '')))
      .filter(Boolean);
    const saveKey = `${vx?.gameDir || ''}::${saves.join('\n')}`;
    if (saveKey !== lastRadarSavesKey) {
      lastRadarSavesKey = saveKey;
      const prev = radarSaveSel.value;
      const opts = [['auto', '自动选用最新存档'], ['', '不联动存档'], ...saves.map(n => [n, n])];
      const next = opts.some(([v]) => v === prev) ? prev : 'auto';
      fillSelect(radarSaveSel, opts, next);
    }
    const loc = getCurrentLocation();
    if (loc.key !== lastRadarLocKey) {
      lastRadarLocKey = loc.key;
      if (loc.mapId !== null && loc.mapId !== undefined) radarMapIn.value = String(loc.mapId);
      if (loc.x !== null && loc.x !== undefined) radarXIn.value = String(loc.x);
      if (loc.y !== null && loc.y !== undefined) radarYIn.value = String(loc.y);
    }
  }

  function renderFocusedEventRoute(data) {
    radarFocusBox.replaceChildren();
    if (!data || typeof data !== 'object') {
      radarFocusBox.hidden = true;
      return;
    }
    const ev = data.target_event;
    const targetDesc = ev
      ? `E#${ev.event_id} ${ev.name || ''} (${ev.x}, ${ev.y})`.trim()
      : (Array.isArray(data.goal) ? `(${data.goal[0]}, ${data.goal[1]})` : '目标');
    const startDesc = Array.isArray(data.start) ? `(${data.start[0]}, ${data.start[1]})` : '起点';
    const head = el('div', '', 'jz-rpg-section-head');
    head.append(el('strong', `🎯 目标走法：${startDesc} → ${targetDesc}`));
    head.append(
      el(
        'span',
        data.reachable ? `可达 · ${data.steps ?? 0} 步` : '不可达',
        data.reachable ? 'jz-badge jz-rpg-badge-on' : 'jz-badge jz-rpg-badge-off',
      ),
    );
    radarFocusBox.append(head);
    if (data.reachable) {
      const stepsLine = formatRouteStepsZh(data.segments);
      const interact = formatInteractNote(data);
      radarFocusBox.append(
        el('p', `走法分步：${stepsLine}${interact ? `（${interact}）` : ''}`, 'jz-rpg-mono'),
      );
      if (Array.isArray(data.vertices) && data.vertices.length > 0) {
        const verts = data.vertices
          .filter(pt => Array.isArray(pt) && pt.length === 2)
          .map(pt => `(${pt[0]},${pt[1]})`)
          .join(' → ');
        if (verts) radarFocusBox.append(el('p', `折线节点：${verts}`, 'jz-rpg-mono'));
      }
    } else {
      radarFocusBox.append(el('p', '当前起点无法通行至该目标（可能被地形/锁门/阻挡事件隔断）。', 'jz-muted'));
    }
    radarFocusBox.hidden = false;
  }

  async function queryRadarEventRoute(mapId, x, y, eventId) {
    const vx = hostApi.getVxState();
    if (!vx?.loaded || !hasVxMapRoutes) return;
    const vxStamp = hostApi.getVxGen();
    const res = await hostApi.fetchVxMapRoutes({
      game_dir: vx.gameDir,
      map_id: mapId,
      x,
      y,
      to_event_id: eventId,
    });
    if (viewDisposed || hostApi.isDisposed() || vxStamp !== hostApi.getVxGen()) return;
    renderFocusedEventRoute(res);
  }

  function renderRadarRoutes(routesData, mapId, x, y) {
    clearDomHandlers(radarRoutesWrap);
    radarRoutesWrap.replaceChildren();
    if (!routesData || typeof routesData !== 'object') return;

    const transfers = Array.isArray(routesData.transfers) ? routesData.transfers : [];
    const reachableTransfers = transfers.filter(tr => tr.reachable);
    const otherEvents = Array.isArray(routesData.other_events) ? routesData.other_events : [];
    const otherSum = routesData.other_events_summary || {};

    const kpi = el('div', '', 'jz-rpg-kpi-grid');
    const cards = [
      ['地图与尺寸', `#${routesData.map_id} ${routesData.map_name || ''} (${routesData.width}x${routesData.height})`.trim()],
      ['可达格数', `${routesData.reachable_tile_count ?? 0} 格`],
      ['传送出口可达', `${reachableTransfers.length} / ${routesData.transfers_total ?? transfers.length}`],
      ['关键交互点可达', `${otherSum.reachable ?? 0} / ${otherSum.total ?? otherEvents.length}`],
    ];
    for (const [label, val] of cards) {
      const box = el('div', '', 'jz-rpg-kpi');
      box.append(el('span', label, 'jz-rpg-kpi-label'), el('strong', val, 'jz-rpg-kpi-value'));
      kpi.append(box);
    }
    radarRoutesWrap.append(kpi);

    if (transfers.length > 0) {
      radarRoutesWrap.append(el('h3', `传送门路线 (${transfers.length})`));
      const { tbody } = makeTable(radarRoutesWrap, ['事件', '坐标', '目标地图', '可达 / 步数', '中文走法路线', '操作']);
      for (const trItem of transfers) {
        const tr = el('tr');
        const reachTd = el('td');
        const reachLabel = trItem.reachable ? `可达 · ${trItem.steps ?? 0}步` : '不可达';
        reachTd.append(
          el('span', reachLabel, trItem.reachable ? 'jz-badge jz-rpg-badge-on' : 'jz-badge jz-rpg-badge-off'),
        );
        const stepDesc = trItem.reachable
          ? `${formatRouteStepsZh(trItem.segments)}${formatInteractNote(trItem) ? ` (${formatInteractNote(trItem)})` : ''}`
          : '—';
        tr.append(
          el('td', `E#${trItem.event_id} ${trItem.event_name || ''}`.trim()),
          el('td', `(${trItem.x}, ${trItem.y})`, 'jz-rpg-mono'),
          el('td', formatTransferDest(trItem), 'jz-rpg-wrap'),
          reachTd,
          el('td', stepDesc, 'jz-rpg-mono jz-rpg-wrap'),
        );
        const actTd = el('td', '', 'jz-rpg-col-actions');
        makeButton(
          actTd,
          '查走法',
          () => hostApi.runTask(() => queryRadarEventRoute(mapId, x, y, trItem.event_id)),
          'jz-rpg-chip-btn',
        );
        tr.append(actTd);
        tbody.append(tr);
      }
    } else {
      radarRoutesWrap.append(el('p', '当前地图未检测到传送门事件。', 'jz-muted'));
    }

    if (otherEvents.length > 0) {
      const shownOthers = otherEvents.slice(0, 20);
      radarRoutesWrap.append(el('h3', `关键交互点 (${shownOthers.length}/${otherEvents.length})`));
      const { tbody } = makeTable(radarRoutesWrap, ['事件', '坐标', '标签', '可达 / 步数', '操作']);
      for (const ev of shownOthers) {
        const tr = el('tr');
        const reachTd = el('td');
        reachTd.append(
          el(
            'span',
            ev.reachable ? `可达 · ${ev.steps ?? 0}步` : '不可达',
            ev.reachable ? 'jz-badge jz-rpg-badge-on' : 'jz-badge jz-rpg-badge-off',
          ),
        );
        tr.append(
          el('td', `E#${ev.event_id} ${ev.name || ''}`.trim()),
          el('td', `(${ev.x}, ${ev.y})`, 'jz-rpg-mono'),
          el('td', (Array.isArray(ev.tags) && ev.tags.length ? ev.tags.join(', ') : ev.trigger_label || '—')),
          reachTd,
        );
        const actTd = el('td', '', 'jz-rpg-col-actions');
        makeButton(
          actTd,
          '查走法',
          () => hostApi.runTask(() => queryRadarEventRoute(mapId, x, y, ev.event_id)),
          'jz-rpg-chip-btn',
        );
        tr.append(actTd);
        tbody.append(tr);
      }
    }
  }

  function renderRadarScout(scoutData) {
    clearDomHandlers(radarScoutWrap);
    radarScoutWrap.replaceChildren();
    if (!scoutData || typeof scoutData !== 'object') return;

    const strip = el('div', '', 'jz-rpg-status-strip');
    strip.append(
      el('span', `侦察地图: ${scoutData.visited_maps_count ?? 0} 张`, 'jz-badge'),
      el('span', `命中事件: ${scoutData.matched_events_count ?? 0} 个`, 'jz-badge jz-rpg-badge-on'),
    );
    if (scoutData.save?.save_name) {
      strip.append(el('span', `已评估存档: ${scoutData.save.save_name}`, 'jz-badge'));
    }
    if (scoutData.truncated_by_max_maps) {
      strip.append(el('span', `已按上限 ${scoutData.max_maps} 张截断`, 'jz-badge jz-rpg-badge-warn'));
    }
    if (Array.isArray(scoutData.skipped_maps) && scoutData.skipped_maps.length > 0) {
      strip.append(el('span', `跳过大图/高扇出: ${scoutData.skipped_maps.length} 张`, 'jz-badge jz-rpg-badge-warn'));
    }
    radarScoutWrap.append(el('h3', '事件侦察与前置条件'), strip);

    const maps = Array.isArray(scoutData.maps) ? scoutData.maps : [];
    const rows = [];
    for (const mp of maps) {
      if (mp.skipped) continue;
      for (const ev of (Array.isArray(mp.events) ? mp.events : [])) {
        rows.push({ mp, ev });
      }
    }

    if (rows.length === 0) {
      radarScoutWrap.append(
        makeEmpty(ctx, '未命中匹配事件', '可清空关键词或提高侦察跳数后重试。'),
      );
      return;
    }

    const { tbody } = makeTable(radarScoutWrap, ['地图 / 跳数', '事件与坐标', '前置开关 / 变量条件', '交互与摘要']);
    for (const { mp, ev } of rows.slice(0, 60)) {
      const tr = el('tr');
      const mapCell = el('td', `[${mp.depth ?? 0}跳] #${mp.map_id} ${mp.map_name || ''}`.trim());

      const evLines = [`E#${ev.event_id} ${ev.name || ''}`.trim(), `(${ev.x}, ${ev.y})`];
      if (ev.route && ev.route.reachable) {
        evLines.push(`可达 ${ev.route.steps ?? 0}步: ${formatRouteStepsZh(ev.route.segments)}`);
      }
      const evCell = el('td', evLines.join(' · '), 'jz-rpg-wrap');

      const condTd = el('td', '', 'jz-rpg-wrap');
      const condWrap = el('div', '', 'jz-rpg-cond-list');
      let condCount = 0;
      const summaryParts = [];
      for (const pg of (Array.isArray(ev.pages) ? ev.pages : [])) {
        const allConds = [
          ...(Array.isArray(pg.conditions) ? pg.conditions : []),
          ...(Array.isArray(pg.branches) ? pg.branches.slice(0, 4) : []),
        ];
        for (const cond of allConds) {
          if (condCount >= 8) break;
          condCount += 1;
          let badgeCls = 'jz-badge';
          if (cond.satisfied === true) badgeCls = 'jz-badge jz-rpg-badge-on';
          else if (cond.satisfied === false) badgeCls = 'jz-badge jz-rpg-badge-off';
          condWrap.append(el('span', String(cond.summary || ''), badgeCls));
        }
        const dlgs = Array.isArray(pg.matched_dialogues) && pg.matched_dialogues.length
          ? pg.matched_dialogues
          : (Array.isArray(pg.dialogues) ? pg.dialogues : []);
        if (dlgs.length > 0) summaryParts.push(`对话: ${dlgs.slice(0, 2).join(' / ')}`);
        if (Array.isArray(pg.choices) && pg.choices.length > 0) {
          summaryParts.push(`选项: ${pg.choices.slice(0, 3).join(' / ')}`);
        }
        if (Array.isArray(pg.transfers) && pg.transfers.length > 0) {
          summaryParts.push(`传送: ${pg.transfers.slice(0, 2).map(formatTransferDest).join(' ; ')}`);
        }
      }
      if (condCount === 0) {
        condWrap.append(el('span', '无前置条件', 'jz-muted'));
      }
      condTd.append(condWrap);

      const sumText = summaryParts.length ? summaryParts.slice(0, 3).join(' | ') : '—';
      tr.append(mapCell, evCell, condTd, el('td', sumText, 'jz-rpg-wrap'));
      tbody.append(tr);
    }
  }

  async function runRadarScan({ sourceLabel = '手动/存档坐标', liveData = null } = {}) {
    const vx = hostApi.getVxState();
    if (!vx?.loaded) throw new Error('请先打开 VX Ace 游戏目录');
    const mapId = parseStrictInt(radarMapIn.value, '地图 ID', { min: 1, max: 9999 });
    const x = parseStrictInt(radarXIn.value, '起点 X', { min: 0, max: 9999 });
    const y = parseStrictInt(radarYIn.value, '起点 Y', { min: 0, max: 9999 });
    const depth = parseStrictInt(radarDepthSel.value || '1', '侦察跳数', { min: 0, max: 3 });
    const query = radarQueryIn.value.trim();
    const saveName = radarSaveSel.value.trim();

    const vxStamp = hostApi.getVxGen();
    const stamp = ++radarGen;
    radarFocusBox.hidden = true;
    radarSourceBadge.textContent = `${sourceLabel} · 扫描中…`;

    const jobs = [];
    if (hasVxMapRoutes) {
      jobs.push(
        hostApi.fetchVxMapRoutes({
          game_dir: vx.gameDir,
          map_id: mapId,
          x,
          y,
          max_routes: 16,
        }),
      );
    } else {
      jobs.push(Promise.resolve(null));
    }
    if (hasVxScout) {
      const scoutParams = {
        game_dir: vx.gameDir,
        map_id: mapId,
        depth,
        max_maps: 12,
        x,
        y,
      };
      if (query) scoutParams.query = query;
      if (saveName) scoutParams.save_name = saveName;
      jobs.push(hostApi.fetchVxScout(scoutParams));
    } else {
      jobs.push(Promise.resolve(null));
    }

    const [routesRes, scoutRes] = await Promise.all(jobs);
    if (viewDisposed || hostApi.isDisposed() || vxStamp !== hostApi.getVxGen() || stamp !== radarGen) {
      return;
    }

    radarLiveStrip.replaceChildren();
    if (liveData && typeof liveData === 'object') {
      const mp = liveData.map || {};
      const pl = liveData.player || {};
      const pt = liveData.party || {};
      radarLiveStrip.append(
        el('span', `活体 PID: ${liveData.pid ?? '—'}`, 'jz-badge jz-rpg-badge-on'),
        el('span', `地图: #${mp.map_id ?? mapId} ${mp.map_name || ''}`.trim(), 'jz-badge'),
        el('span', `实时坐标: (${pl.x ?? x}, ${pl.y ?? y})`, 'jz-badge'),
      );
      if (pt.found) {
        radarLiveStrip.append(el('span', `金币: ${pt.gold ?? '—'} · 步数: ${pt.steps ?? '—'}`, 'jz-badge'));
      }
      radarLiveStrip.hidden = false;
    } else {
      radarLiveStrip.hidden = true;
    }

    radarSourceBadge.textContent = `${sourceLabel} · #${mapId} (${x}, ${y})`;
    if (routesRes) renderRadarRoutes(routesRes, mapId, x, y);
    if (scoutRes) renderRadarScout(scoutRes);
    hostApi.setNotice(`攻略雷达已更新：地图 #${mapId} (${x}, ${y})`);
  }

  async function runRadarWithLive() {
    const vx = hostApi.getVxState();
    if (!vx?.loaded) throw new Error('请先打开 VX Ace 游戏目录');
    const vxStamp = hostApi.getVxGen();
    const stamp = ++radarGen;
    const live = await hostApi.fetchVxLive({ include_route: false });
    if (viewDisposed || hostApi.isDisposed() || vxStamp !== hostApi.getVxGen() || stamp !== radarGen) {
      return;
    }
    const mp = live?.map || {};
    const pl = live?.player || {};
    if (!mp.found || !Number.isInteger(mp.map_id)) {
      throw new Error('实时进程尚未进入地图场景，无法获取地图 ID');
    }
    radarMapIn.value = String(mp.map_id);
    if (pl.found && Number.isInteger(pl.x) && Number.isInteger(pl.y)) {
      radarXIn.value = String(pl.x);
      radarYIn.value = String(pl.y);
    }
    await runRadarScan({ sourceLabel: '实时活体定位', liveData: live });
  }

  async function submitTeleportValues(mapId, x, y, mapName = '') {
    const label = `传送 -> #${mapId}${mapName ? ` ${mapName}` : ''} (${x}, ${y})`;
    if (hostApi.getMode() === 'vxace') {
      const vx = hostApi.getVxState();
      if (!vx?.loaded || !vx?.saveData) {
        throw new Error('请先加载 VX Ace 游戏目录并选择一个存档');
      }
      await hostApi.mutateVx({ teleport: { map_id: mapId, x, y } }, label);
    } else {
      if (!hostApi.getMvState()?.connected) {
        throw new Error('请先连接 MV / MZ 实时会话');
      }
      await hostApi.mutateMv({ teleport: { map_id: mapId, x, y } }, label);
    }
  }

  async function submitTeleportFromInputs() {
    const mapId = parseStrictInt(tpMapIn.value, '目标地图 ID', { min: 1, max: 999999 });
    const x = parseStrictInt(tpXIn.value, 'X 坐标', { min: 0, max: 9999 });
    const y = parseStrictInt(tpYIn.value, 'Y 坐标', { min: 0, max: 9999 });
    await submitTeleportValues(mapId, x, y);
  }

  function renderMapTable() {
    mapBodyWrap.replaceChildren();
    const mode = hostApi.getMode();
    if (!isGameReady()) {
      mapCountBadge.textContent = '0 张地图';
      mapBodyWrap.append(
        makeEmpty(
          ctx,
          mode === 'vxace' ? '尚未加载游戏目录' : '尚未连接 MV / MZ 游戏',
          '请先加载游戏后再浏览地图树与执行坐标传送。',
        ),
      );
      return;
    }

    if (mapsLoadedKey !== currentMapsKey()) {
      mapCountBadge.textContent = '待加载';
      mapBodyWrap.append(
        makeEmpty(ctx, '正在准备地图树', '点击上方「刷新地图」即可加载全部地图并支持实时搜索与一键传送。'),
      );
      return;
    }

    const q = mapQueryIn.value.trim().toLowerCase();
    const rows = q
      ? cachedMaps.filter(m => String(m.id) === q || String(m.id).includes(q) || m.name.toLowerCase().includes(q))
      : cachedMaps;

    mapCountBadge.textContent = q ? `匹配 ${rows.length} / ${cachedMaps.length} 张` : `共 ${cachedMaps.length} 张`;
    if (rows.length === 0) {
      mapBodyWrap.append(
        makeEmpty(
          ctx,
          cachedMaps.length === 0 ? '暂无地图数据' : '未找到匹配的地图',
          cachedMaps.length === 0 ? '未在地图索引中读取到有效地图条目。' : '请更换关键词或清空搜索框查看全地图树。',
        ),
      );
      return;
    }

    const curMapId = getCurrentLocation().mapId;
    const { tbody } = makeTable(mapBodyWrap, ['地图 ID', '地图层级与名称', '父 ID', '操作']);

    for (const m of rows) {
      const tr = el('tr');
      const isCur = curMapId !== null && Number(curMapId) === m.id;
      if (isCur) tr.classList.add('jz-rpg-row-party');

      const prefix = m.depth > 0 ? `${'  '.repeat(Math.min(m.depth, 6))}└─ ` : '';
      const nameTd = el('td');
      if (isCur) {
        const nameBox = el('div', '', 'jz-rpg-row-actions');
        nameBox.append(
          el('span', `${prefix}${m.name || `(Map ${m.id})`}`),
          el('span', '当前', 'jz-badge jz-rpg-badge-on'),
        );
        nameTd.append(nameBox);
      } else {
        nameTd.textContent = `${prefix}${m.name || `(Map ${m.id})`}`;
      }

      tr.append(
        el('td', String(m.id), 'jz-rpg-mono'),
        nameTd,
        el('td', String(m.parent_id || 0), 'jz-rpg-mono'),
      );

      const actTd = el('td', '', 'jz-rpg-col-actions');
      const box = el('div', '', 'jz-rpg-row-actions');
      makeButton(
        box,
        '填入',
        () => {
          tpMapIn.value = String(m.id);
          if (!tpXIn.value.trim()) tpXIn.value = '1';
          if (!tpYIn.value.trim()) tpYIn.value = '1';
          hostApi.setNotice(`已填入传送目标：#${m.id} ${m.name || ''}`.trim());
        },
        'jz-rpg-chip-btn',
      );
      if (!isReadOnly) {
        makeButton(
          box,
          '直传',
          () => hostApi.runTask(async () => {
            const rawX = tpXIn.value.trim();
            const rawY = tpYIn.value.trim();
            const x = rawX !== '' ? parseStrictInt(rawX, 'X 坐标', { min: 0, max: 9999 }) : 1;
            const y = rawY !== '' ? parseStrictInt(rawY, 'Y 坐标', { min: 0, max: 9999 }) : 1;
            tpMapIn.value = String(m.id);
            tpXIn.value = String(x);
            tpYIn.value = String(y);
            await submitTeleportValues(m.id, x, y, m.name);
          }),
          'jz-rpg-chip-btn jz-rpg-write-btn',
        );
      }
      actTd.append(box);
      tr.append(actTd);
      tbody.append(tr);
    }
  }

  async function loadMaps(force = false) {
    if (!isGameReady()) return;
    const key = currentMapsKey();
    if (!force && mapsLoadedKey === key) return;

    const mode = hostApi.getMode();
    const vxStamp = hostApi.getVxGen();
    const mvStamp = hostApi.getMvGen();
    const stamp = ++mapGen;

    let rawList;
    if (mode === 'vxace') {
      const res = await hostApi.fetchVxDatabase({ kind: 'maps', q: '', limit: 2000 });
      if (viewDisposed || hostApi.isDisposed() || hostApi.getMode() !== 'vxace' || vxStamp !== hostApi.getVxGen() || stamp !== mapGen) {
        return;
      }
      rawList = normalizeList(res, 'maps');
    } else {
      const res = await hostApi.fetchMvInspect({ section: 'maps' });
      if (viewDisposed || hostApi.isDisposed() || hostApi.getMode() !== 'mvmz' || mvStamp !== hostApi.getMvGen() || stamp !== mapGen) {
        return;
      }
      rawList = normalizeList(unwrapSection(res, 'maps'), 'maps');
    }

    cachedMaps = buildMapTreeRows(rawList);
    mapsLoadedKey = key;
    renderMapTable();
  }

  async function runVxDiff() {
    const vx = hostApi.getVxState();
    if (!vx?.loaded) throw new Error('请先加载 VX Ace 游戏目录');
    const saveA = diffASel.value;
    const saveB = diffBSel.value;
    if (!saveA || !saveB) throw new Error('请选择两个待对比的存档');

    const vxStamp = hostApi.getVxGen();
    const stamp = ++diffGen;
    let diff;
    try {
      diff = await hostApi.fetchVxDiff({ save_a: saveA, save_b: saveB });
    } catch (err) {
      if (!viewDisposed && !hostApi.isDisposed() && vxStamp === hostApi.getVxGen() && stamp === diffGen) {
        const msg = typeof hostApi.formatError === 'function'
          ? hostApi.formatError(err)
          : (err && err.message ? String(err.message) : String(err));
        diffWrap.replaceChildren(el('p', `存档对比失败：${msg}`, 'jz-rpg-alert'));
      }
      throw err;
    }
    if (viewDisposed || hostApi.isDisposed() || vxStamp !== hostApi.getVxGen() || stamp !== diffGen) {
      return;
    }

    diffWrap.replaceChildren();
    if (!diff || !diff.has_changes) {
      diffWrap.append(
        makeEmpty(ctx, '两个存档完全一致', `${saveA} 与 ${saveB} 之间未检测到金币、地图、开关、变量、背包或角色差异。`),
      );
      return;
    }

    const summaryStrip = el('div', '', 'jz-rpg-kpi-grid');
    const goldDelta = Number(diff.gold?.delta ?? 0);
    const stepsDelta = Number(diff.steps?.delta ?? 0);
    const current = diff.current_location;
    const cards = [
      ['金币变化', `${fmtVal(diff.gold?.before)} → ${fmtVal(diff.gold?.after)} (${goldDelta >= 0 ? '+' : ''}${goldDelta})`],
      ['步数变化', `${fmtVal(diff.steps?.before)} → ${fmtVal(diff.steps?.after)} (${stepsDelta >= 0 ? '+' : ''}${stepsDelta})`],
      ['当前地图与坐标', current
        ? `${locationLabel(current.before)} → ${locationLabel(current.after)}`
        : diff.map?.changed ? `#${diff.map.before?.map_id ?? '—'} → #${diff.map.after?.map_id ?? '—'}` : '未变化'],
      ['开关 / 变量变化数', `${diff.switches?.length ?? 0} / ${diff.variables?.length ?? 0}`],
    ];
    const transfer = diff.pending_transfer;
    if (transfer?.before || transfer?.after) cards.push(['预约传送', `${locationLabel(transfer.before)} → ${locationLabel(transfer.after)}`]);
    for (const [k, v] of cards) {
      const box = el('div', '', 'jz-rpg-kpi');
      box.append(el('span', k, 'jz-rpg-kpi-label'), el('strong', v, 'jz-rpg-kpi-value'));
      summaryStrip.append(box);
    }
    diffWrap.append(summaryStrip);

    const playerEntries = diff.player && typeof diff.player === 'object' ? Object.entries(diff.player) : [];
    const systemEntries = diff.system && typeof diff.system === 'object' ? Object.entries(diff.system) : [];
    if (playerEntries.length > 0 || systemEntries.length > 0) {
      diffWrap.append(el('h3', `玩家与系统状态变化 (${playerEntries.length + systemEntries.length})`));
      const { tbody } = makeTable(diffWrap, ['分类', '属性', '存档 A', '存档 B']);
      for (const [k, rec] of playerEntries) {
        const tr = el('tr');
        tr.append(
          el('td', '玩家'),
          el('td', DIFF_PLAYER_LABELS[k] ? `${DIFF_PLAYER_LABELS[k]} (${k})` : k),
          el('td', fmtVal(rec?.before), 'jz-rpg-mono'),
          el('td', fmtVal(rec?.after), 'jz-rpg-mono'),
        );
        tbody.append(tr);
      }
      for (const [k, rec] of systemEntries) {
        const tr = el('tr');
        tr.append(
          el('td', '系统'),
          el('td', DIFF_SYSTEM_LABELS[k] ? `${DIFF_SYSTEM_LABELS[k]} (${k})` : k),
          el('td', fmtVal(rec?.before), 'jz-rpg-mono'),
          el('td', fmtVal(rec?.after), 'jz-rpg-mono'),
        );
        tbody.append(tr);
      }
    }

    if (Array.isArray(diff.switches) && diff.switches.length > 0) {
      diffWrap.append(el('h3', `开关变化 (${diff.switches.length})`));
      const { tbody } = makeTable(diffWrap, ['ID', '开关名称', '存档 A', '存档 B']);
      for (const s of diff.switches) {
        const tr = el('tr');
        tr.append(
          el('td', String(s.id), 'jz-rpg-mono'),
          el('td', String(s.name || '')),
          el('td', fmtVal(s.before), 'jz-rpg-mono'),
          el('td', fmtVal(s.after), 'jz-rpg-mono'),
        );
        tbody.append(tr);
      }
    }

    if (Array.isArray(diff.variables) && diff.variables.length > 0) {
      diffWrap.append(el('h3', `变量变化 (${diff.variables.length})`));
      const { tbody } = makeTable(diffWrap, ['ID', '变量名称', '存档 A', '存档 B', '差值']);
      for (const v of diff.variables) {
        const tr = el('tr');
        const hasNumDelta = typeof v.delta === 'number';
        const deltaClass = hasNumDelta
          ? (v.delta >= 0 ? 'jz-rpg-diff-pos' : 'jz-rpg-diff-neg')
          : 'jz-rpg-mono';
        const deltaText = hasNumDelta ? `${v.delta >= 0 ? '+' : ''}${v.delta}` : '—';
        tr.append(
          el('td', String(v.id), 'jz-rpg-mono'),
          el('td', String(v.name || '')),
          el('td', fmtVal(v.before), 'jz-rpg-mono'),
          el('td', fmtVal(v.after), 'jz-rpg-mono'),
          el('td', deltaText, deltaClass),
        );
        tbody.append(tr);
      }
    }

    const invAll = [];
    for (const kind of ['items', 'weapons', 'armors']) {
      for (const it of diff.inventory?.[kind] || []) {
        invAll.push({ kind, ...it });
      }
    }
    if (invAll.length > 0) {
      diffWrap.append(el('h3', `背包变化 (${invAll.length})`));
      const { tbody } = makeTable(diffWrap, ['类别', 'ID', '名称', '存档 A', '存档 B', '差值']);
      for (const it of invAll) {
        const tr = el('tr');
        const d = Number(it.delta ?? 0);
        tr.append(
          el('td', INV_KIND_LABELS[it.kind] || it.kind),
          el('td', String(it.id), 'jz-rpg-mono'),
          el('td', String(it.name || '')),
          el('td', String(it.before), 'jz-rpg-mono'),
          el('td', String(it.after), 'jz-rpg-mono'),
          el('td', `${d >= 0 ? '+' : ''}${d}`, d >= 0 ? 'jz-rpg-diff-pos' : 'jz-rpg-diff-neg'),
        );
        tbody.append(tr);
      }
    }

    if (Array.isArray(diff.actors) && diff.actors.length > 0) {
      diffWrap.append(el('h3', `角色变化 (${diff.actors.length})`));
      const { tbody } = makeTable(diffWrap, ['角色 ID', '变化详情']);
      for (const ac of diff.actors) {
        const tr = el('tr');
        tr.append(
          el('td', String(ac.actor_id ?? ac.id ?? '—'), 'jz-rpg-mono'),
          el('td', JSON.stringify(ac.changes || ac), 'jz-rpg-mono jz-rpg-wrap'),
        );
        tbody.append(tr);
      }
    }
  }

  mapQueryIn.oninput = renderMapTable;
  radarQueryIn.onkeydown = ev => {
    if (ev && ev.key === 'Enter' && !ev.isComposing) {
      hostApi.runTask(() => runRadarScan());
    }
  };

  function render() {
    if (viewDisposed || hostApi.isDisposed()) return;
    const mode = hostApi.getMode();
    const ready = isGameReady();
    mapControlsWrap.hidden = !ready;

    if (mapsLoadedKey && mapsLoadedKey !== currentMapsKey()) {
      mapsLoadedKey = '';
      cachedMaps = [];
      mapGen++;
    }

    syncLocationInputs();
    renderMapTable();

    const showDiff = mode === 'vxace' && Boolean(hostApi.getVxState()?.loaded);
    diffCard.hidden = !showDiff;
    if (showDiff) syncDiffSelectors();

    const showRadar = showDiff && hasVxRadar;
    radarCard.hidden = !showRadar;
    if (showRadar) syncRadarInputs();
  }

  function onTabEnter() {
    if (viewDisposed || hostApi.isDisposed()) return;
    render();
    if (isGameReady() && mapsLoadedKey !== currentMapsKey()) {
      hostApi.runTask(() => loadMaps(false));
    }
  }

  function reset() {
    mapGen++;
    diffGen++;
    radarGen++;
    cachedMaps = [];
    mapsLoadedKey = '';
    lastLocKey = '';
    lastSavesKey = '';
    lastRadarLocKey = '';
    lastRadarSavesKey = '';
    mapQueryIn.value = '';
    radarQueryIn.value = '';
    radarSourceBadge.textContent = '待扫描';
    radarLiveStrip.hidden = true;
    radarLiveStrip.replaceChildren();
    radarFocusBox.hidden = true;
    radarFocusBox.replaceChildren();
    clearDomHandlers(radarRoutesWrap);
    clearDomHandlers(radarScoutWrap);
    radarRoutesWrap.replaceChildren(
      makeEmpty(
        ctx,
        '尚未启动攻略雷达',
        hasVxLive
          ? '点击「📡 实时定位并扫描」自动抓取运行中游戏坐标，或填写地图坐标后点击「🧭 寻路与侦察」。'
          : '填写地图 ID 与起点坐标后点击「🧭 寻路与侦察」，获取传送门走法路线与事件前置条件。',
      ),
    );
    radarScoutWrap.replaceChildren();
    diffWrap.replaceChildren(
      makeEmpty(ctx, '尚未执行存档对比', '选择存档 A 与存档 B 后点击「一键对比差异」，查看金币、开关、变量与背包变动。'),
    );
    if (!viewDisposed && !hostApi.isDisposed()) render();
  }

  function dispose() {
    viewDisposed = true;
    mapGen++;
    diffGen++;
    radarGen++;
    cachedMaps = [];
    mapQueryIn.oninput = null;
    radarQueryIn.onkeydown = null;
    if (btnTeleport) btnTeleport.onclick = null;
    btnRefreshMaps.onclick = null;
    btnRunDiff.onclick = null;
    if (btnRadarLive) btnRadarLive.onclick = null;
    btnRadarScan.onclick = null;
    clearDomHandlers(radarRoutesWrap);
    clearDomHandlers(radarScoutWrap);
    clearDomHandlers(mapBodyWrap);
    root.replaceChildren();
  }

  return { root, render, onTabEnter, reset, dispose };
}

// ------------------------------------------------------------------
// 4. 高级与开关视图（开关变量 / 系统音效 / 历史备份回滚 / .jct.json）
// ------------------------------------------------------------------

export function createAdvancedView(hostApi) {
  const { ctx } = hostApi;
  const isReadOnly = Boolean(hostApi.isReadOnly);

  let viewDisposed = false;
  let activeSubTab = 'sw_var';

  let swOffset = 0;
  let swTotal = 0;
  let varOffset = 0;
  let varTotal = 0;
  let swGen = 0;
  let varGen = 0;
  let swVarLoadedKey = '';

  let soundGen = 0;
  let soundsLoadedKey = '';

  let backupGen = 0;
  let backupsLoadedKey = '';
  let autoGen = 0;
  let autoLoadedKey = '';
  let autoDiffGen = 0;
  let selectedDiffSnapId = '';
  let lastAutoStatusData = null;
  let doctorGen = 0;
  let lastLocalJct = null;
  const hasAutoBackup = Boolean(hostApi.hasAutoBackupSupport?.());
  const hasAutoBackupDiff = Boolean(hostApi.hasAutoBackupDiffSupport?.());
  const hasVxDoctor = Boolean(hostApi.hasVxDoctorSupport?.());

  const root = el('div', '', 'jz-stack');

  // --- 顶部子分段导航（按引擎切换可用子页） ---
  const navBarWrap = el('div', '', 'jz-stack');
  const vxSubSegOptions = hasVxDoctor
    ? [
        ['sw_var', '开关与变量'],
        ['sounds', '系统音效微调'],
        ['backups', '历史备份与一键回滚'],
        ['doctor', '运行体检'],
      ]
    : [
        ['sw_var', '开关与变量'],
        ['sounds', '系统音效微调'],
        ['backups', '历史备份与一键回滚'],
      ];
  const vxSubSeg = makeSegmented(
    navBarWrap,
    vxSubSegOptions,
    'sw_var',
    nextTab => switchSubTab(nextTab),
  );
  vxSubSeg.wrap.setAttribute('aria-label', 'VX Ace 高级功能子页');

  const mvSubSegOptions = hasAutoBackup
    ? [
        ['sw_var', '开关与变量'],
        ['backups', '存档自动备份'],
        ['jct', '便携预设 (.jct.json)'],
      ]
    : [
        ['sw_var', '开关与变量'],
        ['jct', '便携预设 (.jct.json)'],
      ];
  const mvSubSeg = makeSegmented(
    navBarWrap,
    mvSubSegOptions,
    'sw_var',
    nextTab => switchSubTab(nextTab),
  );
  mvSubSeg.wrap.setAttribute('aria-label', 'MV/MZ 高级功能子页');
  mvSubSeg.wrap.hidden = true;

  // --- 子页 1：开关与变量 ---
  const swVarPanel = el('div', '', 'jz-stack');
  const swVarEmptyWrap = el('div', '', 'jz-stack');
  const swVarSplit = el('div', '', 'jz-rpg-split');

  // 左栏：全局开关
  const swCard = el('section', '', 'jz-card jz-stack');
  const swTitle = el('h2', '全局开关 (Switches)');
  swCard.append(swTitle);
  const swForm = el('div', '', 'jz-rpg-form-grid');
  const swQuery = makeField(swForm, '搜索名称 / ID', {
    placeholder: '输入关键词或开关 ID',
    labelClass: 'jz-rpg-grow',
  });
  const swOnlyOn = makeField(swForm, '仅看开启 (ON)', { type: 'checkbox' });
  const btnSearchSw = makeButton(swForm, '查询', () => hostApi.runTask(() => loadSwitches(0)), 'jz-btn');
  const swPager = el('div', '', 'jz-rpg-pager');
  const swInfo = el('span', '尚未查询');
  const swPagerBtns = el('div', '', 'jz-rpg-actions');
  const swPrev = makeButton(swPagerBtns, '上一页', () => hostApi.runTask(() => loadSwitches(Math.max(0, swOffset - PAGE_SIZE))));
  const swNext = makeButton(swPagerBtns, '下一页', () => hostApi.runTask(() => loadSwitches(swOffset + PAGE_SIZE)));
  swPrev.disabled = true;
  swNext.disabled = true;
  swPager.append(swInfo, swPagerBtns);
  const swWrap = el('div', '', 'jz-stack');
  swWrap.append(makeEmpty(ctx, '尚未查询开关', '点击「查询」按名称或 ID 浏览并切换全局开关。'));
  swCard.append(swForm, swPager, swWrap);

  let btnDirectSw = null;
  if (!isReadOnly) {
    const swDirect = el('details');
    swDirect.append(el('summary', '按 ID 直接设置任意开关'));
    const row = el('div', '', 'jz-rpg-form-grid');
    const swIdIn = makeField(row, '开关 ID', { type: 'number', min: 1, inputClass: 'jz-rpg-input-sm' });
    const swValLbl = el('label', '目标状态');
    const swValSel = makeSelect(swValLbl, '目标开关状态', [['true', 'ON (开启)'], ['false', 'OFF (关闭)']], 'true');
    row.append(swValLbl);
    btnDirectSw = makeButton(
      row,
      '设置',
      () => hostApi.runTask(async () => {
        const id = parseStrictInt(swIdIn.value, '开关 ID', { min: 1, max: 999999 });
        await mutateSwitch(id, swValSel.value === 'true');
      }),
      'jz-rpg-write-btn',
    );
    swDirect.append(row);
    swCard.append(swDirect);
  }

  // 右栏：全局变量
  const varCard = el('section', '', 'jz-card jz-stack');
  const varTitle = el('h2', '全局变量 (Variables)');
  varCard.append(varTitle);
  const varForm = el('div', '', 'jz-rpg-form-grid');
  const varQuery = makeField(varForm, '搜索名称 / ID', {
    placeholder: '输入关键词或变量 ID',
    labelClass: 'jz-rpg-grow',
  });
  const varNonZero = makeField(varForm, '仅看非零', { type: 'checkbox' });
  const btnSearchVar = makeButton(varForm, '查询', () => hostApi.runTask(() => loadVariables(0)), 'jz-btn');
  const varPager = el('div', '', 'jz-rpg-pager');
  const varInfo = el('span', '尚未查询');
  const varPagerBtns = el('div', '', 'jz-rpg-actions');
  const varPrev = makeButton(varPagerBtns, '上一页', () => hostApi.runTask(() => loadVariables(Math.max(0, varOffset - PAGE_SIZE))));
  const varNext = makeButton(varPagerBtns, '下一页', () => hostApi.runTask(() => loadVariables(varOffset + PAGE_SIZE)));
  varPrev.disabled = true;
  varNext.disabled = true;
  varPager.append(varInfo, varPagerBtns);
  const varWrap = el('div', '', 'jz-stack');
  varWrap.append(makeEmpty(ctx, '尚未查询变量', '点击「查询」按名称或 ID 浏览并修改全局变量。'));
  varCard.append(varForm, varPager, varWrap);

  let btnDirectVar = null;
  if (!isReadOnly) {
    const varDirect = el('details');
    varDirect.append(el('summary', '按 ID 直接设置任意变量'));
    const row = el('div', '', 'jz-rpg-form-grid');
    const varIdIn = makeField(row, '变量 ID', { type: 'number', min: 1, inputClass: 'jz-rpg-input-sm' });
    const varValIn = makeField(row, '新整数值', { type: 'number', inputClass: 'jz-rpg-input-num' });
    btnDirectVar = makeButton(
      row,
      '设置',
      () => hostApi.runTask(async () => {
        const id = parseStrictInt(varIdIn.value, '变量 ID', { min: 1, max: 999999 });
        await mutateVariable(id, varValIn.value);
      }),
      'jz-rpg-write-btn',
    );
    varDirect.append(row);
    varCard.append(varDirect);
  }

  swVarSplit.append(swCard, varCard);
  swVarPanel.append(swVarEmptyWrap, swVarSplit);

  // --- 子页 2：系统音效微调（仅 VX Ace） ---
  const soundsPanel = el('section', '', 'jz-card jz-stack');
  soundsPanel.hidden = true;
  const soundsHead = el('div', '', 'jz-rpg-section-head');
  soundsHead.append(el('h2', '系统音效表 (Data/System.rvdata2)'));
  const soundActions = el('div', '', 'jz-rpg-actions');
  const btnRefreshSounds = makeButton(soundActions, '刷新音效表', () => hostApi.runTask(() => loadVxSounds(true)));
  let btnMuteHarsh = null;
  if (!isReadOnly) {
    btnMuteHarsh = makeButton(
      soundActions,
      '一键静音光标/确定/取消/蜂鸣',
      () => hostApi.runTask(() => submitVxSounds(
        HARSH_SOUND_INDICES.map(index => ({ index, mute: true })),
        '一键静音刺耳 UI 音',
      )),
      'jz-rpg-write-btn',
    );
  }
  soundsHead.append(soundActions);
  soundsPanel.append(
    soundsHead,
    el('p', '修改 System.rvdata2 前自动检测共享 LINK 并在 Data/_versions/ 留底；清空文件名即静音，本会话内可一键恢复原音。', 'jz-muted'),
  );
  const soundsWrap = el('div', '', 'jz-stack');
  soundsWrap.append(makeEmpty(ctx, '尚未读取系统音效', '点击「刷新音效表」查看 24 槽系统音效并一键静音。'));
  soundsPanel.append(soundsWrap);

  // --- 子页 3：自动备份（VX Ace / MV / MZ 通用）与 VX Ace 历史备份回滚 ---
  const backupsPanel = el('div', '', 'jz-stack');
  backupsPanel.hidden = true;

  // 区块 A：存档自动备份（可选，仅当后端声明能力时显示）
  const autoBackupCard = el('section', '', 'jz-card jz-stack jz-rpg-auto-backup');
  autoBackupCard.hidden = !hasAutoBackup;
  const autoHead = el('div', '', 'jz-rpg-section-head');
  const autoHeadLeft = el('div', '', 'jz-rpg-status-strip');
  autoHeadLeft.append(el('h2', '存档自动备份（可选）'));
  const autoStateBadge = el('span', '默认关闭', 'jz-badge jz-rpg-badge-off');
  const autoCountBadge = el('span', '0 份快照', 'jz-badge');
  autoHeadLeft.append(autoStateBadge, autoCountBadge);

  const autoHeadActions = el('div', '', 'jz-rpg-actions');
  const btnAutoRefresh = makeButton(
    autoHeadActions,
    '刷新自动备份',
    () => hostApi.runTask(() => loadAutoBackupStatus(true)),
  );
  let btnAutoRunNow = null;
  if (!isReadOnly) {
    btnAutoRunNow = makeButton(
      autoHeadActions,
      '立即快照',
      () => hostApi.runTask(() => runAutoBackupSnapshot()),
      'jz-btn',
    );
  }
  autoHead.append(autoHeadLeft, autoHeadActions);

  const autoDesc = el(
    'p',
    '零注入外部轮询备份（支持 VX Ace / MV / MZ）：默认关闭不写盘不启线程；按 SHA-256 去重并存放于游戏目录外部隔离区，恢复前自动留存 pre_restore 快照。',
    'jz-muted',
  );
  const autoMetaStrip = el('div', '', 'jz-rpg-status-strip');
  autoMetaStrip.hidden = true;
  const autoEmptyWrap = el('div', '', 'jz-stack');
  const autoBodyWrap = el('div', '', 'jz-stack');
  autoBodyWrap.hidden = true;

  const autoControlsWrap = el('div', '', 'jz-stack jz-rpg-auto-controls');
  let autoToggleCard = null;
  let autoIntervalIn = null;
  let autoMaxSnapsIn = null;
  let autoMaxMbIn = null;
  let autoIncludeAutoChk = null;
  let autoIncludeSysChk = null;
  let btnAutoSaveCfg = null;

  if (hasAutoBackup) {
    autoToggleCard = makeToggleCard(autoControlsWrap, {
      icon: '🛡️',
      title: '启用存档自动备份',
      desc: '开启后按设定间隔轮询存档改动并自动留档；关闭后立即回收后台守护线程',
      checked: false,
      onText: '已开启',
      offText: '已关闭',
      disabled: isReadOnly,
      onToggle: next => {
        if (isReadOnly) return false;
        hostApi.runTask(async () => {
          try {
            await saveAutoBackupConfig(next);
          } catch (err) {
            if (!viewDisposed && autoToggleCard) {
              autoToggleCard.setChecked(!next);
            }
            throw err;
          }
        });
        return true;
      },
    });

    const autoForm = el('div', '', 'jz-rpg-form-grid');
    autoIntervalIn = makeField(autoForm, '间隔 (秒)', {
      type: 'number',
      min: 1,
      max: 300,
      step: 1,
      value: 5,
      disabled: isReadOnly,
      inputClass: 'jz-rpg-input-sm',
      ariaLabel: '自动备份间隔秒数',
    });
    autoMaxSnapsIn = makeField(autoForm, '最多保留 (份)', {
      type: 'number',
      min: 1,
      max: 200,
      step: 1,
      value: 20,
      disabled: isReadOnly,
      inputClass: 'jz-rpg-input-sm',
      ariaLabel: '自动备份最多保留份数',
    });
    autoMaxMbIn = makeField(autoForm, '容量上限 (MB)', {
      type: 'number',
      min: 8,
      max: 2048,
      step: 8,
      value: 128,
      disabled: isReadOnly,
      inputClass: 'jz-rpg-input-sm',
      ariaLabel: '自动备份容量上限 MB',
    });
    autoIncludeAutoChk = makeField(autoForm, '包含自动存档 (AutoSave)', {
      type: 'checkbox',
      value: true,
      disabled: isReadOnly,
    });
    autoIncludeSysChk = makeField(autoForm, '包含系统存档 (SystemSave)', {
      type: 'checkbox',
      value: false,
      disabled: isReadOnly,
    });
    if (!isReadOnly) {
      btnAutoSaveCfg = makeButton(
        autoForm,
        '保存自动备份设置',
        () => hostApi.runTask(() => saveAutoBackupConfig(autoToggleCard ? autoToggleCard.isChecked() : false)),
        'jz-btn',
      );
    }
    autoControlsWrap.append(autoForm);
  }

  const autoSnapsWrap = el('div', '', 'jz-stack');
  autoSnapsWrap.append(makeEmpty(ctx, '暂无自动备份快照', '点击「立即快照」或开启自动备份开关后，此处将显示历史快照列表。'));
  const autoDiffSelectBar = el('div', '', 'jz-rpg-status-strip');
  autoDiffSelectBar.hidden = true;
  const autoDiffWrap = el('div', '', 'jz-stack jz-rpg-auto-diff');
  autoDiffWrap.hidden = true;
  autoBodyWrap.append(autoControlsWrap, autoDiffSelectBar, autoSnapsWrap, autoDiffWrap);
  autoBackupCard.append(autoHead, autoDesc, autoMetaStrip, autoEmptyWrap, autoBodyWrap);

  // 区块 B：历史备份与一键回滚（仅 VX Ace _versions/）
  const vxBackupsCard = el('section', '', 'jz-card jz-stack');
  const backupsHead = el('div', '', 'jz-rpg-section-head');
  const backupsHeadLeft = el('div', '', 'jz-rpg-status-strip');
  backupsHeadLeft.append(el('h2', '历史备份与一键回滚'));
  const backupsCountBadge = el('span', '0 条备份', 'jz-badge');
  backupsHeadLeft.append(backupsCountBadge);
  const btnRefreshBackups = makeButton(
    backupsHead,
    '刷新备份列表',
    () => hostApi.runTask(() => loadVxBackups(true)),
    'jz-btn',
  );
  backupsHead.prepend(backupsHeadLeft);
  const backupsDesc = el('p', '', 'jz-muted');
  vxBackupsCard.append(backupsHead, backupsDesc);
  const backupsWrap = el('div', '', 'jz-stack');
  backupsWrap.append(makeEmpty(ctx, '尚未加载备份列表', '点击「刷新备份列表」扫描最近自动留底的历史版本。'));
  vxBackupsCard.append(backupsWrap);

  backupsPanel.append(autoBackupCard, vxBackupsCard);

  // --- 子页 4：便携预设 .jct.json（仅 MV/MZ） ---
  const jctPanel = el('section', '', 'jz-card jz-stack');
  jctPanel.hidden = true;
  const jctHead = el('div', '', 'jz-rpg-section-head');
  jctHead.append(el('h2', '便携预设 (.jct.json)'));
  const jctActions = el('div', '', 'jz-rpg-actions');
  const btnGenJct = makeButton(
    jctActions,
    '生成 .jct.json 预设',
    () => hostApi.runTask(async () => {
      const res = await hostApi.loadMvJct();
      if (!viewDisposed && !hostApi.isDisposed()) {
        if (res && typeof res === 'object' && !hostApi.getMvState()?.lastJct) {
          lastLocalJct = res.bundle && typeof res.bundle === 'object' ? res.bundle : res;
        } else {
          lastLocalJct = null;
        }
        renderJct();
      }
    }),
    'jz-btn',
  );
  const btnDownloadJct = makeButton(
    jctActions,
    '下载 .jct.json',
    () => hostApi.runTask(() => hostApi.downloadMvJct()),
  );
  const btnCopyJct = makeButton(
    jctActions,
    '复制 JSON',
    () => hostApi.runTask(() => hostApi.copyMvJct()),
  );
  jctHead.append(jctActions);

  const jctBadge = el('span', '', 'jz-badge');
  jctBadge.hidden = true;
  const jctEmptyWrap = el('div', '', 'jz-stack');
  const jctPre = el('pre', '', 'jz-rpg-pre');
  jctPre.hidden = true;
  jctPanel.append(jctHead, jctBadge, jctEmptyWrap, jctPre);

  // --- 子页 5：VX Ace 运行体检（Doctor，仅 VX Ace 且后端声明能力时显示） ---
  const doctorPanel = el('section', '', 'jz-card jz-stack');
  doctorPanel.hidden = true;
  const doctorHead = el('div', '', 'jz-rpg-section-head');
  const doctorHeadLeft = el('div', '', 'jz-rpg-status-strip');
  doctorHeadLeft.append(el('h2', '🩺 运行体检 (VX Ace Doctor)'));
  const doctorStatusBadge = el('span', '未体检', 'jz-badge');
  doctorHeadLeft.append(doctorStatusBadge);
  const doctorActions = el('div', '', 'jz-rpg-actions');
  const doctorIncludeLiveChk = makeField(doctorActions, '包含活进程检测', {
    type: 'checkbox',
    value: true,
    ariaLabel: '体检包含活进程检测',
  });
  const btnRunDoctor = makeButton(
    doctorActions,
    '一键运行体检',
    () => hostApi.runTask(() => runVxDoctor()),
    'jz-btn',
  );
  doctorHead.append(doctorHeadLeft, doctorActions);
  const doctorDesc = el(
    'p',
    '纯只读四维体检：检查 32 位主程序 4GB LAA、存档对象图与高密地图压力、errors.txt 报错中文归因，以及运行中进程内存/GDI/USER 句柄与注入 DLL。',
    'jz-muted',
  );
  const doctorWrap = el('div', '', 'jz-stack');
  doctorWrap.append(
    makeEmpty(ctx, '尚未运行体检', '点击右上角「一键运行体检」，排查高密地图卡顿、2GB 闪退与报错日志根因。'),
  );
  doctorPanel.append(doctorHead, doctorDesc, doctorWrap);

  root.append(navBarWrap, swVarPanel, soundsPanel, backupsPanel, doctorPanel, jctPanel);

  function isSwVarReady() {
    const mode = hostApi.getMode();
    if (mode === 'vxace') {
      const vx = hostApi.getVxState();
      return Boolean(vx?.loaded && !vx.loadingSave && vx.selectedSave && vx.saveData?.save_name === vx.selectedSave);
    }
    return Boolean(hostApi.getMvState()?.connected);
  }

  function currentSwVarKey() {
    const mode = hostApi.getMode();
    if (mode === 'vxace') {
      const vx = hostApi.getVxState();
      return `vxace:${vx?.gameDir || ''}:${vx?.selectedSave || ''}`;
    }
    return `mvmz:${hostApi.getMvGen()}`;
  }

  function currentVxDirKey() {
    return String(hostApi.getVxState()?.gameDir || '');
  }

  function currentAutoDir() {
    return String(hostApi.getAutoBackupGameDir?.() || '').trim();
  }

  function currentAutoDirKey() {
    return `${hostApi.getMode()}:${currentAutoDir()}`;
  }

  function getSaveBackupDirLabel() {
    const vx = hostApi.getVxState();
    if (!vx?.loaded) return '存档目录 _versions/';
    return vx.saveInRoot ? '_versions/' : 'Save/_versions/';
  }

  function syncBackupsCopy() {
    const saveDirText = getSaveBackupDirLabel();
    backupsDesc.textContent = `每次安全写入前都会自动留底到 ${saveDirText} 与 Data/_versions/；执行回滚前会先校验结构完整性并再留一份 pre_restore 副本。`;
  }
  syncBackupsCopy();

  function switchSubTab(nextTab) {
    const mode = hostApi.getMode();
    const vxAllowed = hasVxDoctor ? ['sw_var', 'sounds', 'backups', 'doctor'] : ['sw_var', 'sounds', 'backups'];
    const mvAllowed = hasAutoBackup ? ['sw_var', 'backups', 'jct'] : ['sw_var', 'jct'];
    const allowed = mode === 'vxace' ? vxAllowed : mvAllowed;
    activeSubTab = allowed.includes(nextTab) ? nextTab : 'sw_var';
    syncSubTabVisibility();
    triggerSubTabAutoLoad();
  }

  function syncSubTabVisibility() {
    const mode = hostApi.getMode();
    const isVx = mode === 'vxace';
    const vxAllowed = hasVxDoctor ? ['sw_var', 'sounds', 'backups', 'doctor'] : ['sw_var', 'sounds', 'backups'];
    const mvAllowed = hasAutoBackup ? ['sw_var', 'backups', 'jct'] : ['sw_var', 'jct'];
    vxSubSeg.wrap.hidden = !isVx;
    mvSubSeg.wrap.hidden = isVx;

    if (isVx && !vxAllowed.includes(activeSubTab)) {
      activeSubTab = 'sw_var';
    }
    if (!isVx && !mvAllowed.includes(activeSubTab)) {
      activeSubTab = 'sw_var';
    }
    if (isVx) vxSubSeg.setValue(activeSubTab);
    else mvSubSeg.setValue(activeSubTab);

    swVarPanel.hidden = activeSubTab !== 'sw_var';
    soundsPanel.hidden = !isVx || activeSubTab !== 'sounds';
    backupsPanel.hidden = activeSubTab !== 'backups' || (!isVx && !hasAutoBackup);
    doctorPanel.hidden = !isVx || !hasVxDoctor || activeSubTab !== 'doctor';
    autoBackupCard.hidden = !hasAutoBackup;
    vxBackupsCard.hidden = !isVx;
    jctPanel.hidden = isVx || activeSubTab !== 'jct';

    swTitle.textContent = isVx ? '全局开关 (Switches)' : '实时开关 ($gameSwitches)';
    varTitle.textContent = isVx ? '全局变量 (Variables)' : '实时变量 ($gameVariables)';
  }

  function clearSwVar() {
    swGen++;
    varGen++;
    swVarLoadedKey = '';
    swWrap.replaceChildren();
    varWrap.replaceChildren();
    swInfo.textContent = varInfo.textContent = '尚未查询';
    swPrev.disabled = swNext.disabled = varPrev.disabled = varNext.disabled = true;
    if (btnDirectSw) btnDirectSw.disabled = true;
    if (btnDirectVar) btnDirectVar.disabled = true;
  }

  function syncSwVarReadiness() {
    const mode = hostApi.getMode();
    const ready = isSwVarReady();
    swVarSplit.hidden = !ready;
    swVarEmptyWrap.replaceChildren();
    if (!ready) {
      swVarEmptyWrap.append(
        makeEmpty(
          ctx,
          mode === 'vxace' ? '尚未加载存档' : '尚未连接 MV / MZ 游戏',
          mode === 'vxace'
            ? '请先加载 VX Ace 游戏目录并选择一个存档，即可浏览和修改开关与变量。'
            : '请先连接正在运行的 MV / MZ 游戏，即可实时浏览和修改开关与变量。',
        ),
      );
    }
  }

  async function mutateSwitch(switchId, nextVal) {
    const label = `开关 #${switchId} -> ${nextVal ? 'ON' : 'OFF'}`;
    let res;
    if (hostApi.getMode() === 'vxace') {
      res = await hostApi.mutateVx({ switches: { [String(switchId)]: Boolean(nextVal) } }, label);
    } else {
      res = await hostApi.mutateMv({ switches: { [String(switchId)]: Boolean(nextVal) } }, label);
    }
    if (!viewDisposed && !hostApi.isDisposed() && !isEffectiveDryRun(hostApi, res) && res?.changed !== false) {
      await loadSwitches(swOffset);
    }
  }

  async function mutateVariable(varId, rawVal) {
    const num = parseStrictInt(rawVal, `变量 #${varId}`);
    const label = `变量 #${varId} -> ${num}`;
    let res;
    if (hostApi.getMode() === 'vxace') {
      res = await hostApi.mutateVx({ variables: { [String(varId)]: num } }, label);
    } else {
      res = await hostApi.mutateMv({ variables: { [String(varId)]: num } }, label);
    }
    if (!viewDisposed && !hostApi.isDisposed() && !isEffectiveDryRun(hostApi, res) && res?.changed !== false) {
      await loadVariables(varOffset);
    }
  }

  async function loadSwitches(offset = 0, { retried = false } = {}) {
    if (!isSwVarReady()) return;
    const mode = hostApi.getMode();
    const expectedKey = currentSwVarKey();
    swWrap.replaceChildren();
    if (btnDirectSw) btnDirectSw.disabled = true;
    const stamp = ++swGen;

    let items = [];
    let nextOffset = offset;
    let total = 0;

    if (mode === 'vxace') {
      const save = hostApi.getVxState()?.selectedSave;
      if (!save) throw new Error('请先选择一个 .rvdata2 存档');
      const res = await hostApi.fetchVxSwitches({
        save,
        q: swQuery.value.trim(),
        only_on: Boolean(swOnlyOn.checked),
        offset,
        limit: PAGE_SIZE,
      });
      if (viewDisposed || hostApi.isDisposed() || currentSwVarKey() !== expectedKey || stamp !== swGen) {
        return;
      }
      items = normalizeList(res, 'items');
      nextOffset = Number(res?.offset ?? offset);
      total = Number(res?.total_matched ?? res?.total ?? items.length);
    } else {
      const res = await hostApi.fetchMvInspect({
        section: 'switches',
        q: swQuery.value.trim(),
        only_on: Boolean(swOnlyOn.checked),
        offset,
        limit: PAGE_SIZE,
      });
      if (viewDisposed || hostApi.isDisposed() || currentSwVarKey() !== expectedKey || stamp !== swGen) {
        return;
      }
      const box = unwrapSection(res, 'switches') || {};
      items = normalizeList(box, 'items');
      nextOffset = Number(box.offset ?? offset);
      total = Number(box.total ?? box.total_matched ?? items.length);
    }

    if (!retried && items.length === 0 && nextOffset > 0 && total > 0 && nextOffset >= total) {
      const fallbackOffset = Math.max(0, Math.floor((total - 1) / PAGE_SIZE) * PAGE_SIZE);
      await loadSwitches(fallbackOffset, { retried: true });
      return;
    }

    if (btnDirectSw) btnDirectSw.disabled = false;
    swOffset = nextOffset;
    swTotal = total;
    swInfo.textContent = items.length > 0
      ? `共匹配 ${swTotal} 项 · 当前 ${swOffset + 1}–${swOffset + items.length}`
      : `共匹配 ${swTotal} 项`;
    swPrev.disabled = swOffset <= 0;
    swNext.disabled = swOffset + PAGE_SIZE >= swTotal;

    swWrap.replaceChildren();
    if (items.length === 0) {
      swWrap.append(makeEmpty(ctx, '未找到匹配开关', '可取消勾选「仅看开启」或更换关键词重新查询。'));
      return;
    }

    const headers = isReadOnly ? ['ID', '名称', '状态'] : ['ID', '名称', '状态', '切换'];
    const { tbody } = makeTable(swWrap, headers);
    for (const sw of items) {
      const sid = Number(sw.id);
      const val = Boolean(sw.value);
      const tr = el('tr');
      const stTd = el('td');
      stTd.append(el('span', val ? 'ON' : 'OFF', val ? 'jz-badge jz-rpg-badge-on' : 'jz-badge jz-rpg-badge-off'));
      tr.append(el('td', String(sid), 'jz-rpg-mono'), el('td', String(sw.name || '')), stTd);
      if (!isReadOnly) {
        const td = el('td', '', 'jz-rpg-col-actions');
        const nextLabel = val ? '设为 OFF' : '设为 ON';
        makeButton(
          td,
          nextLabel,
          () => {
            if (stamp !== swGen || currentSwVarKey() !== expectedKey) return;
            hostApi.runTask(() => mutateSwitch(sid, !val));
          },
          'jz-rpg-chip-btn jz-rpg-write-btn',
        );
        tr.append(td);
      }
      tbody.append(tr);
    }
  }

  async function loadVariables(offset = 0, { retried = false } = {}) {
    if (!isSwVarReady()) return;
    const mode = hostApi.getMode();
    const expectedKey = currentSwVarKey();
    varWrap.replaceChildren();
    if (btnDirectVar) btnDirectVar.disabled = true;
    const stamp = ++varGen;

    let items = [];
    let nextOffset = offset;
    let total = 0;

    if (mode === 'vxace') {
      const save = hostApi.getVxState()?.selectedSave;
      if (!save) throw new Error('请先选择一个 .rvdata2 存档');
      const res = await hostApi.fetchVxVariables({
        save,
        q: varQuery.value.trim(),
        non_zero: Boolean(varNonZero.checked),
        offset,
        limit: PAGE_SIZE,
      });
      if (viewDisposed || hostApi.isDisposed() || currentSwVarKey() !== expectedKey || stamp !== varGen) {
        return;
      }
      items = normalizeList(res, 'items');
      nextOffset = Number(res?.offset ?? offset);
      total = Number(res?.total_matched ?? res?.total ?? items.length);
    } else {
      const res = await hostApi.fetchMvInspect({
        section: 'variables',
        q: varQuery.value.trim(),
        non_zero: Boolean(varNonZero.checked),
        offset,
        limit: PAGE_SIZE,
      });
      if (viewDisposed || hostApi.isDisposed() || currentSwVarKey() !== expectedKey || stamp !== varGen) {
        return;
      }
      const box = unwrapSection(res, 'variables') || {};
      items = normalizeList(box, 'items');
      nextOffset = Number(box.offset ?? offset);
      total = Number(box.total ?? box.total_matched ?? items.length);
    }

    if (!retried && items.length === 0 && nextOffset > 0 && total > 0 && nextOffset >= total) {
      const fallbackOffset = Math.max(0, Math.floor((total - 1) / PAGE_SIZE) * PAGE_SIZE);
      await loadVariables(fallbackOffset, { retried: true });
      return;
    }

    if (btnDirectVar) btnDirectVar.disabled = false;
    varOffset = nextOffset;
    varTotal = total;
    varInfo.textContent = items.length > 0
      ? `共匹配 ${varTotal} 项 · 当前 ${varOffset + 1}–${varOffset + items.length}`
      : `共匹配 ${varTotal} 项`;
    varPrev.disabled = varOffset <= 0;
    varNext.disabled = varOffset + PAGE_SIZE >= varTotal;

    varWrap.replaceChildren();
    if (items.length === 0) {
      varWrap.append(makeEmpty(ctx, '未找到匹配变量', '可取消勾选「仅看非零」或更换关键词重新查询。'));
      return;
    }

    const headers = isReadOnly ? ['ID', '名称', '当前值'] : ['ID', '名称', '当前值', '修改值'];
    const { tbody } = makeTable(varWrap, headers);
    for (const v of items) {
      const vid = Number(v.id);
      const tr = el('tr');
      tr.append(
        el('td', String(vid), 'jz-rpg-mono'),
        el('td', String(v.name || '')),
        el('td', fmtVal(v.value), 'jz-rpg-mono'),
      );
      if (!isReadOnly) {
        const td = el('td', '', 'jz-rpg-col-actions');
        const box = el('div', '', 'jz-rpg-row-actions');
        const inp = el('input', '', 'jz-rpg-input-num');
        inp.type = 'number';
        inp.value = typeof v.value === 'number' ? String(v.value) : '0';
        inp.setAttribute('aria-label', `变量 ${vid} 新值`);
        box.append(inp);
        makeButton(
          box,
          '设置',
          () => {
            if (stamp !== varGen || currentSwVarKey() !== expectedKey) return;
            hostApi.runTask(() => mutateVariable(vid, inp.value));
          },
          'jz-rpg-chip-btn jz-rpg-write-btn',
        );
        td.append(box);
        tr.append(td);
      }
      tbody.append(tr);
    }
  }

  async function submitVxSounds(updates, label) {
    if (!hostApi.getVxState()?.loaded) throw new Error('请先加载 VX Ace 游戏目录');
    await hostApi.mutateVxSounds(updates, label);
  }

  async function loadVxSounds(force = false) {
    const vx = hostApi.getVxState();
    if (hostApi.getMode() !== 'vxace' || !vx?.loaded) {
      soundsWrap.replaceChildren(
        makeEmpty(ctx, '尚未加载 VX Ace 游戏目录', '请先打开 VX Ace 游戏目录后再调整系统音效。'),
      );
      return;
    }
    const dirKey = currentVxDirKey();
    if (!force && soundsLoadedKey === dirKey) return;

    const vxStamp = hostApi.getVxGen();
    const stamp = ++soundGen;
    const res = await hostApi.fetchVxDatabase({ kind: 'sounds', q: '', limit: 100 });
    if (viewDisposed || hostApi.isDisposed() || hostApi.getMode() !== 'vxace' || vxStamp !== hostApi.getVxGen() || stamp !== soundGen) {
      return;
    }
    soundsLoadedKey = dirKey;
    const sounds = normalizeList(res, 'sounds');
    const origMap = vx.originalSoundNames instanceof Map ? vx.originalSoundNames : null;

    soundsWrap.replaceChildren();
    if (sounds.length === 0) {
      soundsWrap.append(makeEmpty(ctx, '未读取到系统音效', '请确认 Data/System.rvdata2 存在且结构完整。'));
      return;
    }

    const headers = isReadOnly
      ? ['索引', '用途', '音效文件名', '音量', '音调', '状态']
      : ['索引', '用途', '音效文件名', '音量 (0..100)', '音调 (50..150)', '状态', '操作'];
    const { tbody } = makeTable(soundsWrap, headers);

    for (const se of sounds) {
      const idx = Number(se.index ?? 0);
      const curName = String(se.name || '');
      if (origMap && curName && !origMap.has(idx)) {
        origMap.set(idx, curName);
      }
      const muted = Boolean(se.muted || curName === '');
      const zhLabel = SOUND_ZH_LABELS[idx] || String(se.label || `Sound ${idx}`);
      const tr = el('tr');
      const statusTd = el('td');
      statusTd.append(el('span', muted ? '已静音' : '开启', muted ? 'jz-badge jz-rpg-badge-off' : 'jz-badge jz-rpg-badge-on'));

      tr.append(el('td', String(idx), 'jz-rpg-mono'), el('td', zhLabel));
      if (isReadOnly) {
        tr.append(
          el('td', curName || '（静音）', 'jz-rpg-mono'),
          el('td', fmtVal(se.volume), 'jz-rpg-mono'),
          el('td', fmtVal(se.pitch), 'jz-rpg-mono'),
          statusTd,
        );
      } else {
        const nameIn = el('input', '', 'jz-rpg-input-text');
        nameIn.value = curName;
        nameIn.placeholder = '留空即静音';
        nameIn.setAttribute('aria-label', `音效 ${idx} 文件名`);
        const volIn = el('input', '', 'jz-rpg-input-sm');
        volIn.type = 'number';
        volIn.min = '0';
        volIn.max = '100';
        volIn.value = se.volume !== null && se.volume !== undefined ? String(se.volume) : '80';
        volIn.setAttribute('aria-label', `音效 ${idx} 音量`);
        const pitchIn = el('input', '', 'jz-rpg-input-sm');
        pitchIn.type = 'number';
        pitchIn.min = '50';
        pitchIn.max = '150';
        pitchIn.value = se.pitch !== null && se.pitch !== undefined ? String(se.pitch) : '100';
        pitchIn.setAttribute('aria-label', `音效 ${idx} 音调`);

        for (const inp of [nameIn, volIn, pitchIn]) {
          const td = el('td');
          td.append(inp);
          tr.append(td);
        }
        tr.append(statusTd);

        const td = el('td', '', 'jz-rpg-col-actions');
        const box = el('div', '', 'jz-rpg-row-actions');
        const savedOrig = origMap ? (origMap.get(idx) || '') : '';
        if (!muted) {
          makeButton(
            box,
            '静音',
            () => hostApi.runTask(() => submitVxSounds([{ index: idx, mute: true }], `静音音效 #${idx}`)),
            'jz-rpg-chip-btn',
          );
        } else if (savedOrig) {
          makeButton(
            box,
            '恢复原音',
            () => hostApi.runTask(() => submitVxSounds([{ index: idx, name: savedOrig }], `恢复音效 #${idx}`)),
            'jz-rpg-chip-btn',
          );
        }
        makeButton(
          box,
          '保存',
          () => hostApi.runTask(() => {
            const update = {
              index: idx,
              name: nameIn.value,
              volume: parseStrictInt(volIn.value, '音量', { min: 0, max: 100 }),
              pitch: parseStrictInt(pitchIn.value, '音调', { min: 50, max: 150 }),
            };
            return submitVxSounds([update], `修改音效 #${idx}`);
          }),
          'jz-rpg-chip-btn jz-rpg-write-btn',
        );
        td.append(box);
        tr.append(td);
      }
      tbody.append(tr);
    }
  }

  function clearAutoDiffResult() {
    autoDiffGen += 1;
    clearDomHandlers(autoDiffWrap);
    autoDiffWrap.replaceChildren();
    autoDiffWrap.hidden = true;
  }

  function renderAutoDiffSelectBar() {
    clearDomHandlers(autoDiffSelectBar);
    autoDiffSelectBar.replaceChildren();
    if (!hasAutoBackupDiff || !selectedDiffSnapId) {
      autoDiffSelectBar.hidden = true;
      return;
    }
    autoDiffSelectBar.append(
      el('span', `已选对比基准：${selectedDiffSnapId}（请点击另一份快照的「对比所选」）`, 'jz-badge jz-rpg-badge-on'),
    );
    makeButton(
      autoDiffSelectBar,
      '取消所选',
      () => {
        selectedDiffSnapId = '';
        renderAutoDiffSelectBar();
        if (lastAutoStatusData) {
          renderAutoBackupState(lastAutoStatusData, currentAutoDirKey(), autoGen);
        }
      },
      'jz-rpg-chip-btn',
    );
    autoDiffSelectBar.hidden = false;
  }

  function renderAutoBackupDiff(diff) {
    clearDomHandlers(autoDiffWrap);
    autoDiffWrap.replaceChildren();
    if (!diff || typeof diff !== 'object') {
      autoDiffWrap.hidden = true;
      return;
    }

    const modeLabel = diff.mode === 'snapshot_vs_snapshot'
      ? `快照对比：${diff.snapshot_id_a} vs ${diff.snapshot_id_b}`
      : `快照对比当前存档：${diff.snapshot_id_a} vs 当前 ${diff.save_name || ''}`.trim();

    const head = el('div', '', 'jz-rpg-section-head');
    const headLeft = el('div', '', 'jz-rpg-status-strip');
    headLeft.append(el('h3', modeLabel));
    headLeft.append(el('span', String(diff.engine || '').toUpperCase(), 'jz-badge'));
    headLeft.append(
      el(
        'span',
        diff.same_bytes ? '字节完全一致' : '存在差异',
        diff.same_bytes ? 'jz-badge jz-rpg-badge-ok' : 'jz-badge jz-rpg-badge-warn',
      ),
    );
    const headBtns = el('div', '', 'jz-rpg-actions');
    makeButton(headBtns, '关闭对比', () => clearAutoDiffResult(), 'jz-rpg-chip-btn');
    head.append(headLeft, headBtns);
    autoDiffWrap.append(head);

    const sizeDelta = diff.size_delta;
    const sizeDeltaText = typeof sizeDelta === 'number' ? `${sizeDelta >= 0 ? '+' : ''}${sizeDelta} B` : '—';
    const mtimeDelta = diff.mtime_delta_sec;
    const mtimeText = typeof mtimeDelta === 'number' ? `${mtimeDelta >= 0 ? '+' : ''}${mtimeDelta}s` : '—';
    const metaStrip = el('div', '', 'jz-rpg-status-strip');
    metaStrip.append(
      el('span', `体积差: ${sizeDeltaText}`, 'jz-badge'),
      el('span', `时间差: ${mtimeText}`, 'jz-badge'),
      el('span', `SHA-256: ${String(diff.sha256?.a || '').slice(0, 8)} → ${String(diff.sha256?.b || '缺失').slice(0, 8)}`, 'jz-badge'),
    );
    autoDiffWrap.append(metaStrip);

    if (diff.current_save_missing) {
      autoDiffWrap.append(el('p', '当前游戏目录中不存在同名存档文件。', 'jz-muted'));
    }
    if (diff.semantic_error) {
      autoDiffWrap.append(el('p', `语义解析降级（已展示元信息差）：${diff.semantic_error}`, 'jz-muted'));
    }

    if (diff.semantic_available) {
      const hdr = diff.header || {};
      const loc = diff.location || {};
      const gold = diff.gold || {};
      const fmtLoc = target => (target && target.map_id !== null && target.map_id !== undefined
        ? `#${target.map_id} ${target.map_name || ''} (${target.x ?? '?'}, ${target.y ?? '?'})`.trim()
        : '—');
      const gDelta = gold.delta;
      const gDeltaStr = typeof gDelta === 'number' ? ` (${gDelta >= 0 ? '+' : ''}${gDelta})` : '';
      const lDelta = hdr.lead_level_delta;
      const lDeltaStr = typeof lDelta === 'number' ? ` (${lDelta >= 0 ? '+' : ''}${lDelta})` : '';

      const kpi = el('div', '', 'jz-rpg-kpi-grid');
      const cards = [
        ['坐标与地图', `${fmtLoc(loc.a)} → ${fmtLoc(loc.b)}`],
        ['游玩时间', `${hdr.a?.playtime_s || '—'} → ${hdr.b?.playtime_s || '—'}`],
        ['领队等级', `${fmtVal(hdr.a?.lead_level)} → ${fmtVal(hdr.b?.lead_level)}${lDeltaStr}`],
        ['金币变化', `${fmtVal(gold.a)} → ${fmtVal(gold.b)}${gDeltaStr}`],
        [
          '开关 / 变量 / 物品变化',
          `${diff.switches_changed_total ?? 0} / ${diff.variables_changed_total ?? 0} / ${diff.items_changed_total ?? 0}`,
        ],
      ];
      for (const [label, val] of cards) {
        const box = el('div', '', 'jz-rpg-kpi');
        box.append(el('span', label, 'jz-rpg-kpi-label'), el('strong', val, 'jz-rpg-kpi-value'));
        kpi.append(box);
      }
      autoDiffWrap.append(kpi);

      if (!diff.has_semantic_changes) {
        autoDiffWrap.append(el('p', '两份 VX Ace 存档在坐标、游玩时间、等级、金币、开关、变量与物品上无语义差异。', 'jz-muted'));
      }

      if (Array.isArray(diff.switches_changed) && diff.switches_changed.length > 0) {
        const truncNote = diff.switches_truncated ? `（已截断，共 ${diff.switches_changed_total} 项）` : '';
        autoDiffWrap.append(el('h4', `开关变化 (${diff.switches_changed.length})${truncNote}`));
        const { tbody } = makeTable(autoDiffWrap, ['ID', '开关名称', 'A (改前)', 'B (改后)']);
        for (const sw of diff.switches_changed) {
          const tr = el('tr');
          tr.append(
            el('td', String(sw.id), 'jz-rpg-mono'),
            el('td', String(sw.name || '')),
            el('td', fmtVal(sw.before), 'jz-rpg-mono'),
            el('td', fmtVal(sw.after), 'jz-rpg-mono'),
          );
          tbody.append(tr);
        }
      }

      if (Array.isArray(diff.variables_changed) && diff.variables_changed.length > 0) {
        const truncNote = diff.variables_truncated ? `（已截断，共 ${diff.variables_changed_total} 项）` : '';
        autoDiffWrap.append(el('h4', `变量变化 (${diff.variables_changed.length})${truncNote}`));
        const { tbody } = makeTable(autoDiffWrap, ['ID', '变量名称', 'A (改前)', 'B (改后)', '差值']);
        for (const vr of diff.variables_changed) {
          const tr = el('tr');
          const hasNum = typeof vr.delta === 'number';
          tr.append(
            el('td', String(vr.id), 'jz-rpg-mono'),
            el('td', String(vr.name || '')),
            el('td', fmtVal(vr.before), 'jz-rpg-mono'),
            el('td', fmtVal(vr.after), 'jz-rpg-mono'),
            el(
              'td',
              hasNum ? `${vr.delta >= 0 ? '+' : ''}${vr.delta}` : '—',
              hasNum ? (vr.delta >= 0 ? 'jz-rpg-diff-pos' : 'jz-rpg-diff-neg') : 'jz-rpg-mono',
            ),
          );
          tbody.append(tr);
        }
      }

      if (Array.isArray(diff.items_changed) && diff.items_changed.length > 0) {
        const truncNote = diff.items_truncated ? `（已截断，共 ${diff.items_changed_total} 项）` : '';
        autoDiffWrap.append(el('h4', `物品 / 装备变化 (${diff.items_changed.length})${truncNote}`));
        const { tbody } = makeTable(autoDiffWrap, ['类别', 'ID', '名称', 'A (改前)', 'B (改后)', '差值']);
        for (const it of diff.items_changed) {
          const tr = el('tr');
          const d = Number(it.delta ?? 0);
          tr.append(
            el('td', INV_KIND_LABELS[it.kind] || String(it.kind || '')),
            el('td', String(it.id), 'jz-rpg-mono'),
            el('td', String(it.name || '')),
            el('td', String(it.before), 'jz-rpg-mono'),
            el('td', String(it.after), 'jz-rpg-mono'),
            el('td', `${d >= 0 ? '+' : ''}${d}`, d >= 0 ? 'jz-rpg-diff-pos' : 'jz-rpg-diff-neg'),
          );
          tbody.append(tr);
        }
      }
    } else {
      const { tbody } = makeTable(autoDiffWrap, ['侧别', '来源', '文件名', '时间', '大小', 'SHA-256']);
      for (const [label, side] of [['A (基准)', diff.a], ['B (目标)', diff.b]]) {
        const tr = el('tr');
        tr.append(
          el('td', label),
          el('td', side?.source === 'current' ? '当前存档' : `快照 ${side?.snapshot_id || ''}`, 'jz-rpg-mono'),
          el('td', String(side?.save_name || '—'), 'jz-rpg-mono'),
          el('td', fmtBackupTime(side), 'jz-rpg-mono'),
          el('td', side?.exists ? fmtBytes(side?.size) : '不存在', 'jz-rpg-mono'),
          el('td', String(side?.sha256 || '—').slice(0, 12), 'jz-rpg-mono'),
        );
        tbody.append(tr);
      }
    }

    autoDiffWrap.hidden = false;
  }

  async function runAutoBackupDiff(dir, snapIdA, snapIdB = null) {
    if (!hasAutoBackupDiff) return;
    const expectedKey = currentAutoDirKey();
    const stamp = ++autoDiffGen;
    const params = { game_dir: dir, snapshot_id_a: snapIdA };
    if (snapIdB) params.snapshot_id_b = snapIdB;
    const res = await hostApi.fetchAutoBackupDiff(params);
    if (viewDisposed || hostApi.isDisposed() || currentAutoDirKey() !== expectedKey || stamp !== autoDiffGen) {
      return;
    }
    renderAutoBackupDiff(res);
  }

  function renderAutoBackupState(data, expectedKey, stamp) {
    if (!hasAutoBackup) return;
    if (viewDisposed || hostApi.isDisposed()) return;
    lastAutoStatusData = data;

    const dir = currentAutoDir();
    if (!dir) {
      selectedDiffSnapId = '';
      renderAutoDiffSelectBar();
      clearAutoDiffResult();
      autoStateBadge.textContent = '默认关闭';
      autoStateBadge.className = 'jz-badge jz-rpg-badge-off';
      autoCountBadge.textContent = '0 份快照';
      autoMetaStrip.hidden = true;
      autoMetaStrip.replaceChildren();
      autoBodyWrap.hidden = true;
      autoEmptyWrap.replaceChildren(
        makeEmpty(
          ctx,
          '尚未绑定游戏目录',
          hostApi.getMode() === 'vxace'
            ? '请先在顶部打开 VX Ace 游戏目录，即可按需开启存档自动备份与快照恢复。'
            : '请先在顶部输入 MV / MZ 游戏文件夹路径并点击「自动识别并打开」，即可配置外部存档自动备份与快照恢复。',
        ),
      );
      if (btnAutoRunNow) btnAutoRunNow.disabled = true;
      return;
    }

    autoEmptyWrap.replaceChildren();
    autoBodyWrap.hidden = false;
    if (btnAutoRunNow) btnAutoRunNow.disabled = false;

    const policy = data?.policy || {};
    const enabled = Boolean(policy.enabled ?? data?.enabled);
    const watcherRunning = Boolean(data?.watcher_running);
    autoStateBadge.textContent = enabled ? (watcherRunning ? '自动守护中' : '已启用') : '已关闭';
    autoStateBadge.className = enabled ? 'jz-badge jz-rpg-badge-on' : 'jz-badge jz-rpg-badge-off';

    const snapshots = normalizeList(data, 'snapshots');
    if (selectedDiffSnapId && !snapshots.some(s => String(s.snapshot_id || '') === selectedDiffSnapId)) {
      selectedDiffSnapId = '';
    }
    renderAutoDiffSelectBar();

    const snapCount = Number(data?.snapshot_count ?? snapshots.length);
    const totalBytes = Number(data?.total_bytes ?? 0);
    autoCountBadge.textContent = totalBytes > 0
      ? `共 ${snapCount} 份快照 · ${fmtBytes(totalBytes)}`
      : `共 ${snapCount} 份快照`;

    autoMetaStrip.replaceChildren();
    const engText = String(data?.engine || '').toUpperCase() || '未识别';
    autoMetaStrip.append(
      el('span', `引擎: ${engText}`, 'jz-badge'),
      el('span', `监控存档: ${Number(data?.save_count ?? 0)} 个`, 'jz-badge'),
    );
    if (data?.last_backup_at) {
      autoMetaStrip.append(el('span', `最近备份: ${fmtBackupTime({ created_at: data.last_backup_at })}`, 'jz-badge'));
    }
    if (data?.config_load_failed) {
      autoMetaStrip.append(el('span', '配置读取异常（已暂停覆盖）', 'jz-badge jz-rpg-badge-warn'));
    }
    autoMetaStrip.hidden = false;

    if (autoToggleCard) autoToggleCard.setChecked(enabled);
    if (autoIntervalIn && policy.interval_sec !== undefined) autoIntervalIn.value = String(policy.interval_sec);
    if (autoMaxSnapsIn && policy.max_snapshots !== undefined) autoMaxSnapsIn.value = String(policy.max_snapshots);
    if (autoMaxMbIn && policy.max_total_mb !== undefined) autoMaxMbIn.value = String(policy.max_total_mb);
    if (autoIncludeAutoChk && policy.include_autosave !== undefined) {
      autoIncludeAutoChk.checked = Boolean(policy.include_autosave);
    }
    if (autoIncludeSysChk && policy.include_system_save !== undefined) {
      autoIncludeSysChk.checked = Boolean(policy.include_system_save);
    }

    clearDomHandlers(autoSnapsWrap);
    autoSnapsWrap.replaceChildren();
    if (snapshots.length === 0) {
      autoSnapsWrap.append(
        makeEmpty(
          ctx,
          '暂无自动备份快照',
          '当前未写盘生成快照；可点击右上角「立即快照」手动拍摄首份快照，或开启上方「启用存档自动备份」开关。',
        ),
      );
      return;
    }

    const showActionCol = !isReadOnly || hasAutoBackupDiff;
    const actionHeader = !isReadOnly
      ? (hasAutoBackupDiff ? '对比 / 恢复' : '安全恢复')
      : '只读对比';
    const headers = showActionCol
      ? ['时间', '存档文件', '触发方式', '大小', 'SHA-256', actionHeader]
      : ['时间', '存档文件', '触发方式', '大小', 'SHA-256'];
    const { tbody } = makeTable(autoSnapsWrap, headers);

    for (const snap of snapshots) {
      const snapId = String(snap.snapshot_id || '');
      const saveName = String(snap.save_name || '—');
      const reasonLabel = formatAutoBackupReason(snap.reason);
      const shaShort = String(snap.sha256 || '').slice(0, 10) || '—';

      const tr = el('tr');
      if (selectedDiffSnapId && selectedDiffSnapId === snapId) {
        tr.classList.add('jz-rpg-row-selected');
      }
      const reasonTd = el('td');
      reasonTd.append(
        el(
          'span',
          reasonLabel,
          snap.reason === 'watch' ? 'jz-badge jz-rpg-badge-on' : 'jz-badge',
        ),
      );
      tr.append(
        el('td', fmtBackupTime(snap), 'jz-rpg-mono'),
        el('td', saveName, 'jz-rpg-mono'),
        reasonTd,
        el('td', fmtBytes(snap.size), 'jz-rpg-mono'),
        el('td', shaShort, 'jz-rpg-mono'),
      );
      if (showActionCol) {
        const td = el('td', '', 'jz-rpg-col-actions');
        const box = el('div', '', 'jz-rpg-row-actions');
        if (hasAutoBackupDiff) {
          makeButton(
            box,
            '对比当前',
            () => {
              if (stamp !== autoGen || currentAutoDirKey() !== expectedKey) return;
              hostApi.runTask(() => runAutoBackupDiff(dir, snapId, null));
            },
            'jz-rpg-chip-btn',
          );
          const isSelectedBase = selectedDiffSnapId === snapId;
          makeButton(
            box,
            isSelectedBase ? '已选基准' : '对比所选',
            () => {
              if (stamp !== autoGen || currentAutoDirKey() !== expectedKey) return;
              if (!selectedDiffSnapId) {
                selectedDiffSnapId = snapId;
                renderAutoBackupState(data, expectedKey, stamp);
                hostApi.setNotice(`已选定基准快照 ${snapId}，请点击另一份快照的「对比所选」`);
                return;
              }
              if (selectedDiffSnapId === snapId) {
                selectedDiffSnapId = '';
                renderAutoBackupState(data, expectedKey, stamp);
                return;
              }
              const baseId = selectedDiffSnapId;
              hostApi.runTask(() => runAutoBackupDiff(dir, baseId, snapId));
            },
            'jz-rpg-chip-btn',
          );
        }
        if (!isReadOnly) {
          makeButton(
            box,
            '预检',
            () => {
              if (stamp !== autoGen || currentAutoDirKey() !== expectedKey) return;
              hostApi.runTask(() => hostApi.restoreAutoBackup({
                game_dir: dir,
                snapshot_id: snapId,
                dry_run: true,
              }));
            },
            'jz-rpg-chip-btn',
          );
          makeButton(
            box,
            '↩️ 恢复',
            () => {
              if (stamp !== autoGen || currentAutoDirKey() !== expectedKey) return;
              hostApi.runTask(async () => {
                const res = await hostApi.restoreAutoBackup({
                  game_dir: dir,
                  snapshot_id: snapId,
                });
                if (!viewDisposed && !hostApi.isDisposed() && res?.restored) {
                  await loadAutoBackupStatus(true);
                }
              });
            },
            'jz-rpg-chip-btn jz-rpg-write-btn',
          );
        }
        td.append(box);
        tr.append(td);
      }
      tbody.append(tr);
    }
  }

  function collectAutoPolicy(enabledFlag) {
    const intervalSec = parseStrictFiniteNumber(autoIntervalIn?.value, '自动备份间隔(秒)', {
      min: 1,
      max: 300,
    });
    const maxSnapshots = parseStrictInt(autoMaxSnapsIn?.value, '最多保留份数', {
      min: 1,
      max: 200,
    });
    const maxTotalMb = parseStrictInt(autoMaxMbIn?.value, '容量上限(MB)', {
      min: 8,
      max: 2048,
    });
    return {
      enabled: Boolean(enabledFlag),
      interval_sec: intervalSec,
      max_snapshots: maxSnapshots,
      max_total_mb: maxTotalMb,
      include_autosave: Boolean(autoIncludeAutoChk?.checked),
      include_system_save: Boolean(autoIncludeSysChk?.checked),
    };
  }

  async function loadAutoBackupStatus(force = false) {
    if (!hasAutoBackup) return;
    const dir = currentAutoDir();
    const expectedKey = currentAutoDirKey();
    if (!dir) {
      autoLoadedKey = '';
      renderAutoBackupState(null, expectedKey, ++autoGen);
      return;
    }
    if (!force && autoLoadedKey === expectedKey) return;

    const stamp = ++autoGen;
    const res = await hostApi.fetchAutoBackupStatus({ game_dir: dir, limit: 30 });
    if (viewDisposed || hostApi.isDisposed() || currentAutoDirKey() !== expectedKey || stamp !== autoGen) {
      return;
    }
    autoLoadedKey = expectedKey;
    renderAutoBackupState(res, expectedKey, stamp);
  }

  async function saveAutoBackupConfig(enabledFlag) {
    const dir = currentAutoDir();
    if (!dir) throw new Error('请先打开或识别一个游戏目录');
    const expectedKey = currentAutoDirKey();
    const policy = collectAutoPolicy(enabledFlag);
    const stamp = ++autoGen;
    const res = await hostApi.configureAutoBackup({
      game_dir: dir,
      ...policy,
    });
    if (viewDisposed || hostApi.isDisposed() || currentAutoDirKey() !== expectedKey || stamp !== autoGen) {
      return;
    }
    autoLoadedKey = expectedKey;
    renderAutoBackupState(res, expectedKey, stamp);
  }

  async function runAutoBackupSnapshot() {
    const dir = currentAutoDir();
    if (!dir) throw new Error('请先打开或识别一个游戏目录');
    const expectedKey = currentAutoDirKey();
    const stamp = ++autoGen;
    const res = await hostApi.runAutoBackupNow({ game_dir: dir });
    if (viewDisposed || hostApi.isDisposed() || currentAutoDirKey() !== expectedKey || stamp !== autoGen) {
      return;
    }
    autoLoadedKey = expectedKey;
    renderAutoBackupState(res?.status || res, expectedKey, stamp);
  }

  async function loadVxBackups(force = false) {
    const vx = hostApi.getVxState();
    if (hostApi.getMode() !== 'vxace' || !vx?.loaded) {
      backupsCountBadge.textContent = '0 条备份';
      backupsWrap.replaceChildren(
        makeEmpty(ctx, '尚未加载 VX Ace 游戏目录', '请先打开 VX Ace 游戏目录后再查看历史备份。'),
      );
      return;
    }
    const dirKey = currentVxDirKey();
    if (!force && backupsLoadedKey === dirKey) return;

    const vxStamp = hostApi.getVxGen();
    const stamp = ++backupGen;
    const res = await hostApi.fetchVxBackups();
    if (viewDisposed || hostApi.isDisposed() || hostApi.getMode() !== 'vxace' || vxStamp !== hostApi.getVxGen() || stamp !== backupGen) {
      return;
    }
    backupsLoadedKey = dirKey;
    syncBackupsCopy();
    const list = normalizeList(res, 'backups');
    backupsCountBadge.textContent = `共 ${list.length} 条备份`;

    backupsWrap.replaceChildren();
    if (list.length === 0) {
      const saveDirText = getSaveBackupDirLabel();
      backupsWrap.append(
        makeEmpty(ctx, '暂无自动备份记录', `在 ${saveDirText} 与 Data/_versions/ 下尚未发现历史备份；执行任意写入后将自动生成。`),
      );
      return;
    }

    const headers = isReadOnly
      ? ['时间', '类型', '目标文件', '标签', '大小']
      : ['时间', '类型', '目标文件', '标签', '大小', '回滚操作'];
    const { tbody } = makeTable(backupsWrap, headers);

    for (const item of list) {
      const scope = resolveBackupScope(item);
      const scopeLabel = scope === 'save' ? '存档' : (scope === 'data' ? '数据库' : scope);
      const targetName = String(item.target_name ?? item.filename ?? item.name ?? '—');
      const tagText = String(item.tag ?? item.op_tag ?? item.label ?? '—');
      const relPath = String(item.backup_rel_path ?? item.rel_path ?? '');

      const tr = el('tr');
      const scopeTd = el('td');
      scopeTd.append(
        el('span', scopeLabel, scope === 'save' ? 'jz-badge jz-rpg-badge-on' : 'jz-badge'),
      );
      tr.append(
        el('td', fmtBackupTime(item), 'jz-rpg-mono'),
        scopeTd,
        el('td', targetName, 'jz-rpg-mono'),
        el('td', tagText, 'jz-rpg-mono'),
        el('td', fmtBytes(item.size ?? item.size_bytes), 'jz-rpg-mono'),
      );
      if (!isReadOnly) {
        const td = el('td', '', 'jz-rpg-col-actions');
        makeButton(
          td,
          '↩️ 恢复此版本',
          () => hostApi.runTask(async () => {
            if (!relPath) throw new Error('备份相对路径缺失，无法恢复');
            await hostApi.restoreVxBackup(relPath);
          }),
          'jz-rpg-chip-btn jz-rpg-write-btn',
        );
        tr.append(td);
      }
      tbody.append(tr);
    }
  }

  function renderVxDoctorReport(report) {
    clearDomHandlers(doctorWrap);
    doctorWrap.replaceChildren();
    if (!report || typeof report !== 'object') {
      doctorStatusBadge.textContent = '未体检';
      doctorStatusBadge.className = 'jz-badge';
      doctorWrap.append(
        makeEmpty(ctx, '尚未运行体检', '点击右上角「一键运行体检」，排查高密地图卡顿、2GB 闪退与报错日志根因。'),
      );
      return;
    }

    const level = String(report.summary_level || 'ok').toLowerCase();
    doctorStatusBadge.textContent = DOCTOR_LEVEL_ZH[level] || level.toUpperCase();
    doctorStatusBadge.className = level === 'critical'
      ? 'jz-badge jz-rpg-badge-crit'
      : (level === 'warn' ? 'jz-badge jz-rpg-badge-warn' : 'jz-badge jz-rpg-badge-ok');

    const fc = report.findings_count || {};
    const summaryStrip = el('div', '', 'jz-rpg-status-strip');
    summaryStrip.append(
      el('span', `高危: ${fc.critical ?? 0}`, (fc.critical ?? 0) > 0 ? 'jz-badge jz-rpg-badge-crit' : 'jz-badge'),
      el('span', `警告: ${fc.warn ?? 0}`, (fc.warn ?? 0) > 0 ? 'jz-badge jz-rpg-badge-warn' : 'jz-badge'),
      el('span', `提示: ${fc.info ?? 0}`, 'jz-badge'),
    );
    if (report.via_symlink_wrapper) {
      summaryStrip.append(el('span', '经 MTool 联接只读解析', 'jz-badge'));
    }
    doctorWrap.append(summaryStrip);

    const findings = Array.isArray(report.findings) ? report.findings : [];
    if (findings.length > 0) {
      doctorWrap.append(el('h3', `告警与修复建议 (${findings.length})`));
      const fList = el('div', '', 'jz-rpg-finding-list');
      for (const item of findings) {
        const sev = String(item.severity || 'info').toLowerCase();
        const card = el('div', '', `jz-rpg-finding jz-rpg-finding-${sev}`);
        const top = el('div', '', 'jz-rpg-status-strip');
        top.append(
          el(
            'span',
            DOCTOR_SEV_ZH[sev] || sev.toUpperCase(),
            sev === 'critical' ? 'jz-badge jz-rpg-badge-crit' : (sev === 'warn' ? 'jz-badge jz-rpg-badge-warn' : 'jz-badge'),
          ),
          el('span', String(item.title || ''), 'jz-rpg-finding-title'),
        );
        card.append(top);
        if (item.detail) card.append(el('p', String(item.detail), 'jz-rpg-finding-detail'));
        if (item.suggestion) card.append(el('p', `建议：${item.suggestion}`, 'jz-rpg-finding-suggest'));
        fList.append(card);
      }
      doctorWrap.append(fList);
    } else {
      doctorWrap.append(makeEmpty(ctx, '体检通过（健康）', '未检测到 2GB LAA 缺失、存档膨胀、高密位图震荡或报错日志风险。'));
    }

    const grid = el('div', '', 'jz-rpg-doctor-grid');

    // 1. 4GB LAA
    const laa = report.laa || {};
    const laaBox = el('div', '', 'jz-rpg-doctor-box');
    laaBox.append(el('h3', '1. 主程序 4GB LAA 检查'));
    if (laa.found) {
      if (laa.valid_pe) {
        laaBox.append(
          el(
            'span',
            laa.laa_enabled ? '已开启 4GB LAA' : (laa.needs_laa_patch ? '未开启 LAA（仅 2GB 上限）' : '非 32 位 PE'),
            laa.laa_enabled ? 'jz-badge jz-rpg-badge-ok' : 'jz-badge jz-rpg-badge-warn',
          ),
          el('p', `格式: ${laa.pe_format || '—'} / ${laa.machine_name || '—'} · Characteristics=${laa.characteristics_hex || '—'}`, 'jz-rpg-mono'),
        );
      } else {
        laaBox.append(el('p', `PE 头解析异常：${laa.error || laa.error_code || '未知错误'}`));
      }
    } else {
      laaBox.append(el('p', '未在游戏根目录找到主程序 .exe。'));
    }
    grid.append(laaBox);

    // 2. 存档与高密地图指标
    const sm = report.save_map || {};
    const smBox = el('div', '', 'jz-rpg-doctor-box');
    smBox.append(el('h3', '2. 存档膨胀与高密地图'));
    if (sm.has_save) {
      smBox.append(
        el('p', `存档: ${sm.save_name || '—'} (${sm.save_size_mb ?? '—'} MiB) · 对象 ${sm.total_objects ?? 0} / 节点 ${sm.total_ast_nodes ?? 0}`, 'jz-rpg-mono'),
        el(
          'p',
          `地图 #${sm.map_id ?? '—'} · 活跃事件 ${sm.active_events ?? 0} · 并行事件 ${sm.parallel_events ?? 0} · 行走图种类 ${sm.unique_character_names ?? 0}`,
          'jz-rpg-mono',
        ),
        el(
          'p',
          `激活并行公共事件: ${sm.active_parallel_common_events ?? 0} · 地图缩放模式: ${sm.zoom_mode ? '已开启' : '关闭'}`,
        ),
      );
      if (Array.isArray(sm.top_bloat_keys) && sm.top_bloat_keys.length > 0) {
        const topDesc = sm.top_bloat_keys
          .slice(0, 3)
          .map(k => `${k.key}(${(Number(k.byte_ratio || 0) * 100).toFixed(1)}%)`)
          .join(' / ');
        smBox.append(el('p', `体积占比前键: ${topDesc}`, 'jz-rpg-mono'));
      }
    } else {
      smBox.append(el('p', '未检测到可分析的 .rvdata2 存档。'));
    }
    grid.append(smBox);

    // 3. errors.txt 归因
    const elog = report.errors_log || {};
    const elogBox = el('div', '', 'jz-rpg-doctor-box');
    elogBox.append(el('h3', '3. errors.txt 报错日志归因'));
    if (elog.exists && elog.latest) {
      const latest = elog.latest;
      elogBox.append(
        el('p', `共 ${elog.entries_count ?? 1} 条记录 · 最新: ${latest.exception_class || '未知异常'}${latest.script_location ? ` (${latest.script_location})` : ''}`, 'jz-rpg-mono'),
        el('p', `归因: ${latest.diagnosis_zh || '—'}`),
      );
      if (latest.suggestion_zh) elogBox.append(el('p', `建议: ${latest.suggestion_zh}`));
    } else if (elog.exists) {
      elogBox.append(el('p', '存在 errors.txt，但未解析出有效异常堆栈。'));
    } else {
      elogBox.append(el('p', '目录中未发现 errors.txt 报错日志。'));
    }
    grid.append(elogBox);

    // 4. 活进程指标
    const live = report.live || {};
    const liveBox = el('div', '', 'jz-rpg-doctor-box');
    liveBox.append(el('h3', '4. 活进程运行指标'));
    if (live.skipped) {
      liveBox.append(el('p', '本次已跳过活进程检测（未勾选包含活进程检测）。'));
    } else if (live.running) {
      const ratioStr = typeof live.memory_pressure_ratio === 'number'
        ? `（${(live.memory_pressure_ratio * 100).toFixed(1)}% / ${live.va_limit_gb ?? 2}GB）`
        : '';
      liveBox.append(
        el('p', `PID ${live.pid ?? '—'} (${live.name || 'Game.exe'})`, 'jz-rpg-mono'),
        el('p', `虚拟内存: ${live.virtual_mb ?? '—'} MiB · 私有内存: ${live.private_mb ?? '—'} MiB ${ratioStr}`, 'jz-rpg-mono'),
        el('p', `GDI 句柄: ${fmtVal(live.gdi_handles)} · USER 句柄: ${fmtVal(live.user_handles)} · 总句柄: ${fmtVal(live.handle_count)}`, 'jz-rpg-mono'),
      );
      const dlls = Array.isArray(live.non_system_dlls) ? live.non_system_dlls : [];
      if (dlls.length > 0) {
        const preview = dlls.slice(0, 5).map(d => `${d.name}(${d.category})`).join(', ');
        liveBox.append(el('p', `非系统模块 (${dlls.length}): ${preview}`, 'jz-rpg-mono'));
      } else {
        liveBox.append(el('p', '未检测到可疑非系统注入 DLL。'));
      }
    } else {
      liveBox.append(el('p', '未检测到与当前游戏目录匹配的运行中进程。'));
    }
    grid.append(liveBox);

    doctorWrap.append(grid);
  }

  async function runVxDoctor() {
    const vx = hostApi.getVxState();
    if (hostApi.getMode() !== 'vxace' || !vx?.loaded) {
      throw new Error('请先打开 VX Ace 游戏目录后再运行体检');
    }
    const vxStamp = hostApi.getVxGen();
    const stamp = ++doctorGen;
    const params = {
      game_dir: vx.gameDir,
      include_live: doctorIncludeLiveChk.checked ? '1' : '0',
    };
    if (vx.selectedSave) params.save_name = vx.selectedSave;
    const report = await hostApi.fetchVxDoctor(params);
    if (viewDisposed || hostApi.isDisposed() || vxStamp !== hostApi.getVxGen() || stamp !== doctorGen) {
      return;
    }
    renderVxDoctorReport(report);
    const levelLabel = DOCTOR_LEVEL_ZH[String(report?.summary_level || 'ok').toLowerCase()] || '完成';
    hostApi.setNotice(`VX Ace 运行体检完成：${levelLabel}`);
  }

  function renderJct() {
    const bundle = hostApi.getMvState()?.lastJct || lastLocalJct || null;
    jctEmptyWrap.replaceChildren();
    if (!bundle) {
      btnDownloadJct.disabled = true;
      btnCopyJct.disabled = true;
      jctBadge.hidden = true;
      jctPre.hidden = true;
      jctPre.textContent = '';
      jctEmptyWrap.append(
        makeEmpty(
          ctx,
          '尚未生成便携预设 (.jct.json)',
          '点击上方「生成 .jct.json 预设」可随时生成标准 MV / MZ 便携修改器预设包，无需等待连接。',
        ),
      );
      return;
    }

    btnDownloadJct.disabled = false;
    btnCopyJct.disabled = false;
    const addrCount = Array.isArray(bundle?.table?.addresses) ? bundle.table.addresses.length : 0;
    const cmdCount = Array.isArray(bundle?.table?.commands) ? bundle.table.commands.length : 0;
    const checksum = String(bundle?.checksum || '').slice(0, 12);
    jctBadge.textContent = `v${bundle?.format_version || '1.0'} · ${addrCount} 地址 / ${cmdCount} 命令 · SHA256 ${checksum || '—'}`;
    jctBadge.hidden = false;
    jctPre.textContent = JSON.stringify(bundle, null, 2);
    jctPre.hidden = false;
  }

  function triggerSubTabAutoLoad() {
    if (viewDisposed || hostApi.isDisposed()) return;
    if (activeSubTab === 'sw_var') {
      syncSwVarReadiness();
      if (isSwVarReady()) {
        const key = currentSwVarKey();
        if (swVarLoadedKey !== key) {
          swVarLoadedKey = key;
          const targetSwOffset = swOffset;
          const targetVarOffset = varOffset;
          hostApi.runTask(async () => {
            try {
              await Promise.all([loadSwitches(targetSwOffset), loadVariables(targetVarOffset)]);
            } catch (err) {
              if (swVarLoadedKey === key) swVarLoadedKey = '';
              throw err;
            }
          });
        }
      }
      return;
    }
    if (activeSubTab === 'sounds') {
      if (hostApi.getMode() === 'vxace' && hostApi.getVxState()?.loaded) {
        if (soundsLoadedKey !== currentVxDirKey()) {
          hostApi.runTask(() => loadVxSounds(false));
        }
      } else {
        soundsWrap.replaceChildren(
          makeEmpty(ctx, '尚未加载 VX Ace 游戏目录', '请先打开 VX Ace 游戏目录后再调整系统音效。'),
        );
      }
      return;
    }
    if (activeSubTab === 'backups') {
      if (hasAutoBackup) {
        if (currentAutoDir()) {
          if (autoLoadedKey !== currentAutoDirKey()) {
            hostApi.runTask(() => loadAutoBackupStatus(false));
          }
        } else {
          renderAutoBackupState(null, currentAutoDirKey(), ++autoGen);
        }
      }
      if (hostApi.getMode() === 'vxace') {
        if (hostApi.getVxState()?.loaded) {
          if (backupsLoadedKey !== currentVxDirKey()) {
            hostApi.runTask(() => loadVxBackups(false));
          }
        } else {
          backupsCountBadge.textContent = '0 条备份';
          clearDomHandlers(backupsWrap);
          backupsWrap.replaceChildren(
            makeEmpty(ctx, '尚未加载 VX Ace 游戏目录', '请先打开 VX Ace 游戏目录后再查看历史备份。'),
          );
        }
      }
      return;
    }
    if (activeSubTab === 'jct') {
      renderJct();
    }
  }

  swQuery.onkeydown = ev => {
    if (ev && ev.key === 'Enter') hostApi.runTask(() => loadSwitches(0));
  };
  swOnlyOn.onchange = () => {
    if (isSwVarReady()) hostApi.runTask(() => loadSwitches(0));
  };
  varQuery.onkeydown = ev => {
    if (ev && ev.key === 'Enter') hostApi.runTask(() => loadVariables(0));
  };
  varNonZero.onchange = () => {
    if (isSwVarReady()) hostApi.runTask(() => loadVariables(0));
  };

  async function syncExternalChange({ swVar = false, resetPage = false, sounds = false, backups = false } = {}) {
    if (viewDisposed || hostApi.isDisposed()) return;
    const isVisible = !root.hidden;
    const isVx = hostApi.getMode() === 'vxace';
    const tasks = [];

    if (swVar) {
      if (resetPage) {
        swOffset = 0;
        swTotal = 0;
        varOffset = 0;
        varTotal = 0;
      }
      clearSwVar();
      if (isVisible && activeSubTab === 'sw_var' && isSwVarReady()) {
        const key = currentSwVarKey();
        swVarLoadedKey = key;
        const targetSwOffset = resetPage ? 0 : swOffset;
        const targetVarOffset = resetPage ? 0 : varOffset;
        tasks.push(
          Promise.all([loadSwitches(targetSwOffset), loadVariables(targetVarOffset)]).catch(err => {
            if (swVarLoadedKey === key) swVarLoadedKey = '';
            throw err;
          }),
        );
      }
    }

    if (sounds) {
      soundsLoadedKey = '';
      soundGen++;
      if (isVisible && isVx && activeSubTab === 'sounds' && hostApi.getVxState()?.loaded) {
        tasks.push(loadVxSounds(true));
      }
    }

    if (backups) {
      backupsLoadedKey = '';
      backupGen++;
      autoLoadedKey = '';
      autoGen++;
      if (isVisible && activeSubTab === 'backups') {
        if (isVx && hostApi.getVxState()?.loaded) {
          tasks.push(loadVxBackups(true));
        }
        if (hasAutoBackup && currentAutoDir()) {
          tasks.push(loadAutoBackupStatus(true));
        }
      }
    }

    if (tasks.length > 0) {
      await Promise.all(tasks);
    }
  }

  function render() {
    if (viewDisposed || hostApi.isDisposed()) return;
    syncSubTabVisibility();
    syncSwVarReadiness();
    syncBackupsCopy();
    if (swVarLoadedKey && swVarLoadedKey !== currentSwVarKey()) {
      swOffset = 0;
      swTotal = 0;
      varOffset = 0;
      varTotal = 0;
      clearSwVar();
    }
    if (soundsLoadedKey && soundsLoadedKey !== currentVxDirKey()) {
      soundsLoadedKey = '';
      soundGen++;
    }
    if (backupsLoadedKey && backupsLoadedKey !== currentVxDirKey()) {
      backupsLoadedKey = '';
      backupGen++;
    }
    if (autoLoadedKey && autoLoadedKey !== currentAutoDirKey()) {
      autoLoadedKey = '';
      autoGen++;
      selectedDiffSnapId = '';
      lastAutoStatusData = null;
      renderAutoDiffSelectBar();
      clearAutoDiffResult();
    }
    if (hasAutoBackup && activeSubTab === 'backups' && !currentAutoDir()) {
      renderAutoBackupState(null, currentAutoDirKey(), ++autoGen);
    }
    if (activeSubTab === 'jct') renderJct();
  }

  function onTabEnter() {
    if (viewDisposed || hostApi.isDisposed()) return;
    render();
    triggerSubTabAutoLoad();
  }

  function reset() {
    clearSwVar();
    soundGen++;
    backupGen++;
    autoGen++;
    autoDiffGen++;
    doctorGen++;
    selectedDiffSnapId = '';
    lastAutoStatusData = null;
    swOffset = 0;
    swTotal = 0;
    varOffset = 0;
    varTotal = 0;
    soundsLoadedKey = '';
    backupsLoadedKey = '';
    autoLoadedKey = '';
    lastLocalJct = null;
    swQuery.value = '';
    swOnlyOn.checked = false;
    varQuery.value = '';
    varNonZero.checked = false;
    swInfo.textContent = '尚未查询';
    varInfo.textContent = '尚未查询';
    swPrev.disabled = true;
    swNext.disabled = true;
    varPrev.disabled = true;
    varNext.disabled = true;
    swWrap.replaceChildren(makeEmpty(ctx, '尚未查询开关', '点击「查询」按名称或 ID 浏览并切换全局开关。'));
    varWrap.replaceChildren(makeEmpty(ctx, '尚未查询变量', '点击「查询」按名称或 ID 浏览并修改全局变量。'));
    soundsWrap.replaceChildren(makeEmpty(ctx, '尚未读取系统音效', '点击「刷新音效表」查看 24 槽系统音效并一键静音。'));
    backupsCountBadge.textContent = '0 条备份';
    clearDomHandlers(backupsWrap);
    backupsWrap.replaceChildren(makeEmpty(ctx, '尚未加载备份列表', '点击「刷新备份列表」扫描最近自动留底的历史版本。'));
    autoStateBadge.textContent = '默认关闭';
    autoStateBadge.className = 'jz-badge jz-rpg-badge-off';
    autoCountBadge.textContent = '0 份快照';
    autoMetaStrip.hidden = true;
    autoMetaStrip.replaceChildren();
    renderAutoDiffSelectBar();
    clearAutoDiffResult();
    clearDomHandlers(autoSnapsWrap);
    autoSnapsWrap.replaceChildren(makeEmpty(ctx, '暂无自动备份快照', '点击「立即快照」或开启自动备份开关后，此处将显示历史快照列表。'));
    if (autoToggleCard) autoToggleCard.setChecked(false);
    renderVxDoctorReport(null);
    if (!viewDisposed && !hostApi.isDisposed()) render();
  }

  function dispose() {
    viewDisposed = true;
    swGen++;
    varGen++;
    soundGen++;
    backupGen++;
    autoGen++;
    autoDiffGen++;
    doctorGen++;
    selectedDiffSnapId = '';
    lastAutoStatusData = null;
    lastLocalJct = null;
    swQuery.onkeydown = null;
    swOnlyOn.onchange = null;
    varQuery.onkeydown = null;
    varNonZero.onchange = null;
    btnSearchSw.onclick = null;
    btnSearchVar.onclick = null;
    swPrev.onclick = null;
    swNext.onclick = null;
    varPrev.onclick = null;
    varNext.onclick = null;
    if (btnDirectSw) btnDirectSw.onclick = null;
    if (btnDirectVar) btnDirectVar.onclick = null;
    btnRefreshSounds.onclick = null;
    if (btnMuteHarsh) btnMuteHarsh.onclick = null;
    btnRefreshBackups.onclick = null;
    btnAutoRefresh.onclick = null;
    if (btnAutoRunNow) btnAutoRunNow.onclick = null;
    if (btnAutoSaveCfg) btnAutoSaveCfg.onclick = null;
    if (autoToggleCard?.button) autoToggleCard.button.onclick = null;
    if (autoIntervalIn) autoIntervalIn.onchange = null;
    if (autoMaxSnapsIn) autoMaxSnapsIn.onchange = null;
    if (autoMaxMbIn) autoMaxMbIn.onchange = null;
    if (autoIncludeAutoChk) autoIncludeAutoChk.onchange = null;
    if (autoIncludeSysChk) autoIncludeSysChk.onchange = null;
    btnRunDoctor.onclick = null;
    doctorIncludeLiveChk.onchange = null;
    btnGenJct.onclick = null;
    btnDownloadJct.onclick = null;
    btnCopyJct.onclick = null;
    clearDomHandlers(autoDiffSelectBar);
    clearDomHandlers(autoDiffWrap);
    clearDomHandlers(autoSnapsWrap);
    clearDomHandlers(backupsWrap);
    clearDomHandlers(doctorWrap);
    clearSegmentedHandlers(vxSubSeg);
    clearSegmentedHandlers(mvSubSeg);
    root.replaceChildren();
  }

  return { root, render, onTabEnter, syncExternalChange, clearSwVar, reset, dispose };
}
