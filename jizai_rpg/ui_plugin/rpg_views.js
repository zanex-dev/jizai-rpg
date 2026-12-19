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

  let viewDisposed = false;
  let mapGen = 0;
  let diffGen = 0;
  let cachedMaps = [];
  let mapsLoadedKey = '';
  let lastLocKey = '';
  let lastSavesKey = '';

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

  root.append(mapCard, diffCard);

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
    cachedMaps = [];
    mapsLoadedKey = '';
    lastLocKey = '';
    lastSavesKey = '';
    mapQueryIn.value = '';
    diffWrap.replaceChildren(
      makeEmpty(ctx, '尚未执行存档对比', '选择存档 A 与存档 B 后点击「一键对比差异」，查看金币、开关、变量与背包变动。'),
    );
    if (!viewDisposed && !hostApi.isDisposed()) render();
  }

  function dispose() {
    viewDisposed = true;
    mapGen++;
    diffGen++;
    cachedMaps = [];
    mapQueryIn.oninput = null;
    if (btnTeleport) btnTeleport.onclick = null;
    btnRefreshMaps.onclick = null;
    btnRunDiff.onclick = null;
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
  let lastLocalJct = null;

  const root = el('div', '', 'jz-stack');

  // --- 顶部子分段导航（按引擎切换可用子页） ---
  const navBarWrap = el('div', '', 'jz-stack');
  const vxSubSeg = makeSegmented(
    navBarWrap,
    [
      ['sw_var', '开关与变量'],
      ['sounds', '系统音效微调'],
      ['backups', '历史备份与一键回滚'],
    ],
    'sw_var',
    nextTab => switchSubTab(nextTab),
  );
  vxSubSeg.wrap.setAttribute('aria-label', 'VX Ace 高级功能子页');

  const mvSubSeg = makeSegmented(
    navBarWrap,
    [
      ['sw_var', '开关与变量'],
      ['jct', '便携预设 (.jct.json)'],
    ],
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

  // --- 子页 3：历史备份与一键回滚（仅 VX Ace） ---
  const backupsPanel = el('section', '', 'jz-card jz-stack');
  backupsPanel.hidden = true;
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
  backupsPanel.append(backupsHead, backupsDesc);
  const backupsWrap = el('div', '', 'jz-stack');
  backupsWrap.append(makeEmpty(ctx, '尚未加载备份列表', '点击「刷新备份列表」扫描最近自动留底的历史版本。'));
  backupsPanel.append(backupsWrap);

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

  root.append(navBarWrap, swVarPanel, soundsPanel, backupsPanel, jctPanel);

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
    const allowed = mode === 'vxace' ? ['sw_var', 'sounds', 'backups'] : ['sw_var', 'jct'];
    activeSubTab = allowed.includes(nextTab) ? nextTab : 'sw_var';
    syncSubTabVisibility();
    triggerSubTabAutoLoad();
  }

  function syncSubTabVisibility() {
    const mode = hostApi.getMode();
    const isVx = mode === 'vxace';
    vxSubSeg.wrap.hidden = !isVx;
    mvSubSeg.wrap.hidden = isVx;

    if (isVx && !['sw_var', 'sounds', 'backups'].includes(activeSubTab)) {
      activeSubTab = 'sw_var';
    }
    if (!isVx && !['sw_var', 'jct'].includes(activeSubTab)) {
      activeSubTab = 'sw_var';
    }
    if (isVx) vxSubSeg.setValue(activeSubTab);
    else mvSubSeg.setValue(activeSubTab);

    swVarPanel.hidden = activeSubTab !== 'sw_var';
    soundsPanel.hidden = !isVx || activeSubTab !== 'sounds';
    backupsPanel.hidden = !isVx || activeSubTab !== 'backups';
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
      if (hostApi.getMode() === 'vxace' && hostApi.getVxState()?.loaded) {
        if (backupsLoadedKey !== currentVxDirKey()) {
          hostApi.runTask(() => loadVxBackups(false));
        }
      } else {
        backupsCountBadge.textContent = '0 条备份';
        backupsWrap.replaceChildren(
          makeEmpty(ctx, '尚未加载 VX Ace 游戏目录', '请先打开 VX Ace 游戏目录后再查看历史备份。'),
        );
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
      if (isVisible && isVx && activeSubTab === 'backups' && hostApi.getVxState()?.loaded) {
        tasks.push(loadVxBackups(true));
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
    swOffset = 0;
    swTotal = 0;
    varOffset = 0;
    varTotal = 0;
    soundsLoadedKey = '';
    backupsLoadedKey = '';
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
    backupsWrap.replaceChildren(makeEmpty(ctx, '尚未加载备份列表', '点击「刷新备份列表」扫描最近自动留底的历史版本。'));
    if (!viewDisposed && !hostApi.isDisposed()) render();
  }

  function dispose() {
    viewDisposed = true;
    swGen++;
    varGen++;
    soundGen++;
    backupGen++;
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
    btnGenJct.onclick = null;
    btnDownloadJct.onclick = null;
    btnCopyJct.onclick = null;
    clearSegmentedHandlers(vxSubSeg);
    clearSegmentedHandlers(mvSubSeg);
    root.replaceChildren();
  }

  return { root, render, onTabEnter, syncExternalChange, clearSwVar, reset, dispose };
}
