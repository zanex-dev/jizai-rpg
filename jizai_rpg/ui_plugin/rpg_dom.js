// RPG Studio 公共 DOM 原语、常量表与纯数据工具（严格遵守无内联样式与纯 DOM 构造约束）

export const RPG_EXTRA_API = Object.freeze({
  ARM: '/api/rpg/arm',
  DISARM: '/api/rpg/disarm',
  LIBRARY: '/api/rpg/library',
  LIBRARY_REMOVE: '/api/rpg/library/remove',
  DETECT: '/api/rpg/detect',
  VXACE_BACKUPS: '/api/rpg/vxace/backups',
  VXACE_RESTORE: '/api/rpg/vxace/restore',
  VXACE_LIVE: '/api/rpg/vxace/live',
  VXACE_MAP_ROUTES: '/api/rpg/vxace/map/routes',
  VXACE_SCOUT: '/api/rpg/vxace/scout',
  VXACE_DOCTOR: '/api/rpg/vxace/doctor',
  MVMZ_SCAN: '/api/rpg/mvmz/scan',
  MVMZ_LAUNCH: '/api/rpg/mvmz/launch',
  BACKUP_AUTO_STATUS: '/api/rpg/backup/auto/status',
  BACKUP_AUTO_CONFIG: '/api/rpg/backup/auto/config',
  BACKUP_AUTO_RUN: '/api/rpg/backup/auto/run',
  BACKUP_AUTO_RESTORE: '/api/rpg/backup/auto/restore',
  BACKUP_AUTO_DIFF: '/api/rpg/backup/auto/diff',
});

export const SOUND_ZH_LABELS = Object.freeze({
  0: '光标 (Cursor)',
  1: '确定/开菜单 (OK)',
  2: '取消 (Cancel)',
  3: '蜂鸣/错误 (Buzzer)',
  4: '装备 (Equip)',
  5: '存档 (Save)',
  6: '读档 (Load)',
  7: '战斗开始 (Battle Start)',
  8: '逃跑 (Escape)',
  9: '敌方攻击 (Enemy Attack)',
  10: '敌方受伤 (Enemy Damage)',
  11: '敌方倒下 (Enemy Collapse)',
  12: 'Boss 倒下 1',
  13: 'Boss 倒下 2',
  14: '我方受伤 (Actor Damage)',
  15: '我方倒下 (Actor Collapse)',
  16: '恢复 (Recovery)',
  17: '未命中 (Miss)',
  18: '回避 (Evasion)',
  19: '魔法回避 (Magic Evasion)',
  20: '魔法反射 (Magic Reflection)',
  21: '商店 (Shop)',
  22: '使用物品 (Use Item)',
  23: '使用技能 (Use Skill)',
});

export const HARSH_SOUND_INDICES = Object.freeze([0, 1, 2, 3]);

export const INV_KIND_LABELS = Object.freeze({
  items: '道具',
  weapons: '武器',
  armors: '防具',
});

export const MOVE_SPEED_STEPS = Object.freeze([
  Object.freeze({ value: 1, label: '1', hint: '极慢' }),
  Object.freeze({ value: 2, label: '2', hint: '很慢' }),
  Object.freeze({ value: 3, label: '3', hint: '较慢' }),
  Object.freeze({ value: 4, label: '4 标准', hint: '1x' }),
  Object.freeze({ value: 5, label: '5 疾走', hint: '2x' }),
  Object.freeze({ value: 6, label: '6 极速', hint: '4x' }),
]);

export const GOLD_PRESETS = Object.freeze([
  Object.freeze({ label: '+10万', delta: 100000 }),
  Object.freeze({ label: '+100万', delta: 1000000 }),
  Object.freeze({ label: '设为 9999万', set: 99999999 }),
]);

export function el(tag, text = '', className = '') {
  const node = document.createElement(tag);
  if (text !== '' && text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

export function makeButton(parent, label, onClick, className = '') {
  const btn = el('button', label, className);
  btn.type = 'button';
  btn.onclick = onClick;
  if (parent) parent.append(btn);
  return btn;
}

export function fillSelect(sel, entries = [], selected = '') {
  const pairs = (Array.isArray(entries) ? entries : []).map(entry => {
    if (Array.isArray(entry)) return [entry[0], entry[1] ?? entry[0]];
    if (entry && typeof entry === 'object') return [entry.value ?? '', entry.label ?? entry.value ?? ''];
    return [entry, entry];
  });
  const nodes = pairs.map(([val, label]) => {
    const opt = el('option', label);
    opt.value = String(val);
    return opt;
  });
  sel.replaceChildren(...nodes);
  const targetVal = String(selected ?? '');
  if (pairs.some(([val]) => String(val) === targetVal)) {
    sel.value = targetVal;
  } else if (pairs.length > 0) {
    sel.value = String(pairs[0][0]);
  } else {
    sel.value = '';
  }
}

export function makeSelect(parent, ariaLabel, entries = [], selected = '') {
  const sel = el('select');
  if (ariaLabel) sel.setAttribute('aria-label', ariaLabel);
  fillSelect(sel, entries, selected);
  if (parent) parent.append(sel);
  return sel;
}

export function makeField(parent, title, opts = {}) {
  const label = el('label', title, opts.labelClass || '');
  const input = el('input', '', opts.inputClass || '');
  input.type = opts.type || 'text';
  if (opts.placeholder) input.placeholder = opts.placeholder;
  if (opts.value !== undefined) {
    if (input.type === 'checkbox') input.checked = Boolean(opts.value);
    else input.value = String(opts.value);
  }
  if (opts.min !== undefined) input.min = String(opts.min);
  if (opts.max !== undefined) input.max = String(opts.max);
  if (opts.step !== undefined) input.step = String(opts.step);
  if (opts.readOnly) input.readOnly = true;
  if (opts.disabled) input.disabled = true;
  if (opts.ariaLabel) input.setAttribute('aria-label', opts.ariaLabel);
  if (opts.title) label.title = opts.title;
  if (opts.type === 'checkbox') {
    label.className = opts.labelClass || 'jz-rpg-check';
    label.replaceChildren(input, el('span', title));
  } else {
    label.append(input);
  }
  if (parent) parent.append(label);
  return input;
}

export function makeTable(parent, headers, tableClass = 'jz-table jz-rpg-table') {
  const scroll = el('div', '', 'jz-rpg-scroll');
  const table = el('table', '', tableClass);
  const thead = el('thead');
  const headRow = el('tr');
  for (const h of headers) {
    const th = el('th', h);
    th.scope = 'col';
    headRow.append(th);
  }
  thead.append(headRow);
  const tbody = el('tbody');
  table.append(thead, tbody);
  scroll.append(table);
  if (parent) parent.append(scroll);
  return { scroll, table, tbody };
}

export function makeEmpty(ctx, title, detail) {
  if (ctx?.kit && typeof ctx.kit.emptyState === 'function') {
    return ctx.kit.emptyState(title, detail);
  }
  const box = el('div', '', 'jz-empty');
  box.setAttribute('role', 'status');
  box.append(el('h3', title), el('p', detail || ''));
  return box;
}

export function makeToggleCard(
  parent,
  {
    icon = '',
    title = '',
    desc = '',
    checked = false,
    onText = '已开启',
    offText = '已关闭',
    disabled = false,
    onToggle = null,
  } = {},
) {
  const button = el('button', '', 'jz-rpg-toggle-card');
  button.type = 'button';

  const head = el('span', '', 'jz-rpg-toggle-head');
  const titleWrap = el('span', '', 'jz-rpg-toggle-title-wrap');
  if (icon) {
    const iconEl = el('span', icon, 'jz-rpg-toggle-icon');
    iconEl.setAttribute('aria-hidden', 'true');
    titleWrap.append(iconEl);
  }
  const titleEl = el('span', title, 'jz-rpg-toggle-title');
  titleWrap.append(titleEl);

  const badge = el('span', '', 'jz-badge jz-rpg-toggle-badge');
  head.append(titleWrap, badge);
  button.append(head);

  if (desc) {
    button.append(el('span', desc, 'jz-rpg-toggle-desc'));
  }

  let current = Boolean(checked);

  function setChecked(flag) {
    current = Boolean(flag);
    button.setAttribute('aria-pressed', current ? 'true' : 'false');
    if (current) {
      button.classList.add('is-on');
      badge.textContent = onText;
      badge.className = 'jz-badge jz-rpg-toggle-badge jz-rpg-badge-on';
    } else {
      button.classList.remove('is-on');
      badge.textContent = offText;
      badge.className = 'jz-badge jz-rpg-toggle-badge jz-rpg-badge-off';
    }
  }

  function setDisabled(flag) {
    const dis = Boolean(flag);
    button.disabled = dis;
    if (dis) {
      button.classList.add('is-disabled');
      button.setAttribute('aria-disabled', 'true');
    } else {
      button.classList.remove('is-disabled');
      button.setAttribute('aria-disabled', 'false');
    }
  }

  function isChecked() {
    return current;
  }

  const api = { card: button, button, badge, setChecked, setDisabled, isChecked };

  button.onclick = () => {
    if (button.disabled) return;
    const prev = current;
    const next = !current;
    setChecked(next);
    if (typeof onToggle === 'function') {
      const res = onToggle(next, api);
      if (res === false) setChecked(prev);
    }
  };

  setChecked(current);
  setDisabled(disabled);

  if (parent) parent.append(button);
  return api;
}

export function makeSegmented(parent, options = [], selected = '', onSelect = null) {
  const wrap = el('div', '', 'jz-rpg-segmented');
  wrap.setAttribute('role', 'group');

  const items = (Array.isArray(options) ? options : []).map(opt => {
    if (Array.isArray(opt)) {
      return {
        rawValue: opt[0],
        key: String(opt[0] ?? ''),
        label: String(opt[1] ?? opt[0] ?? ''),
        hint: '',
      };
    }
    if (opt && typeof opt === 'object') {
      const rawValue = opt.value;
      return {
        rawValue,
        key: String(rawValue ?? ''),
        label: String(opt.label ?? rawValue ?? ''),
        hint: opt.hint !== undefined && opt.hint !== null ? String(opt.hint) : '',
      };
    }
    return {
      rawValue: opt,
      key: String(opt ?? ''),
      label: String(opt ?? ''),
      hint: '',
    };
  });

  let currentValue = selected;
  const buttons = [];

  function setValue(val) {
    const targetKey = String(val ?? '');
    let matched = false;
    items.forEach((item, idx) => {
      const btn = buttons[idx];
      const active = item.key === targetKey;
      if (active) {
        matched = true;
        currentValue = item.rawValue;
        btn.classList.add('is-active');
        btn.setAttribute('aria-pressed', 'true');
        btn.setAttribute('aria-selected', 'true');
      } else {
        btn.classList.remove('is-active');
        btn.setAttribute('aria-pressed', 'false');
        btn.setAttribute('aria-selected', 'false');
      }
    });
    if (!matched) {
      currentValue = val;
    }
  }

  function getValue() {
    return currentValue;
  }

  function setDisabled(flag) {
    const dis = Boolean(flag);
    if (dis) wrap.classList.add('is-disabled');
    else wrap.classList.remove('is-disabled');
    for (const btn of buttons) {
      btn.disabled = dis;
    }
  }

  const api = { wrap, buttons, setValue, getValue, setDisabled };

  for (const item of items) {
    const btn = el('button', '', 'jz-rpg-seg-btn');
    btn.type = 'button';
    btn.append(el('span', item.label, 'jz-rpg-seg-label'));
    if (item.hint) {
      btn.append(el('span', item.hint, 'jz-rpg-seg-hint'));
    }
    btn.onclick = () => {
      if (btn.disabled) return;
      const prevValue = currentValue;
      setValue(item.rawValue);
      if (typeof onSelect === 'function') {
        const res = onSelect(item.rawValue, api);
        if (res === false) setValue(prevValue);
      }
    };
    buttons.push(btn);
    wrap.append(btn);
  }

  setValue(selected);
  if (parent) parent.append(wrap);
  return api;
}

export function fmtVal(value) {
  if (value === undefined || value === null) return '—';
  if (typeof value === 'boolean') return value ? 'ON' : 'OFF';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

export function fmtGold(value) {
  if (value === undefined || value === null || value === '' || typeof value === 'boolean') {
    return '—';
  }
  const num = typeof value === 'number' ? value : Number(String(value).trim());
  if (!Number.isFinite(num)) return String(value);
  const intPart = Math.trunc(num);
  const sign = intPart < 0 ? '-' : '';
  const digits = String(Math.abs(intPart)).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return `${sign}${digits}`;
}

export function parseStrictInt(raw, fieldLabel, { min = -2147483648, max = 2147483647 } = {}) {
  const text = String(raw ?? '').trim();
  if (!/^-?\d+$/.test(text)) {
    throw new Error(`${fieldLabel} 必须是整数`);
  }
  const num = Number(text);
  if (!Number.isSafeInteger(num) || num < min || num > max) {
    throw new Error(`${fieldLabel} 超出允许范围 [${min}, ${max}]`);
  }
  return num;
}

export function normalizeList(payload, preferredKey = '') {
  if (Array.isArray(payload)) return payload;
  if (!payload || typeof payload !== 'object') return [];
  const candidates = [
    preferredKey,
    'items',
    'entries',
    'rows',
    'results',
    'data',
    'maps',
    'actors',
    'sounds',
    'backups',
    'targets',
    'games',
  ].filter(Boolean);
  for (const key of candidates) {
    const val = payload[key];
    if (Array.isArray(val)) return val;
    if (val && typeof val === 'object') {
      return Object.entries(val).map(([k, item]) => (
        item && typeof item === 'object' ? { id: Number(k), ...item } : { id: Number(k), value: item }
      ));
    }
  }
  return [];
}

export function unwrapSection(payload, section) {
  if (!payload || typeof payload !== 'object') return payload;
  if (payload[section] !== undefined) return payload[section];
  if (payload.data !== undefined) return payload.data;
  return payload;
}

export function buildMapTreeRows(rawMaps) {
  if (!Array.isArray(rawMaps)) return [];
  const byId = new Map();
  for (const item of rawMaps) {
    if (!item || typeof item !== 'object') continue;
    const id = Number(item.id ?? item.map_id ?? 0);
    if (!(id > 0)) continue;
    byId.set(id, {
      id,
      name: String(item.name || ''),
      parent_id: Number(item.parent_id ?? item.parentId ?? 0),
      order: Number(item.order ?? 0),
    });
  }
  const childrenMap = new Map();
  const roots = [];
  for (const m of byId.values()) {
    if (m.parent_id > 0 && byId.has(m.parent_id) && m.parent_id !== m.id) {
      if (!childrenMap.has(m.parent_id)) childrenMap.set(m.parent_id, []);
      childrenMap.get(m.parent_id).push(m);
    } else {
      roots.push(m);
    }
  }
  const sortFn = (a, b) => (a.order - b.order) || (a.id - b.id);
  roots.sort(sortFn);
  for (const list of childrenMap.values()) list.sort(sortFn);

  const ordered = [];
  const visited = new Set();
  const walk = (node, depth) => {
    if (visited.has(node.id)) return;
    visited.add(node.id);
    ordered.push({ ...node, depth });
    const kids = childrenMap.get(node.id) || [];
    for (const child of kids) walk(child, depth + 1);
  };
  for (const r of roots) walk(r, 0);
  for (const m of [...byId.values()].sort(sortFn)) {
    if (!visited.has(m.id)) walk(m, 0);
  }
  return ordered;
}
