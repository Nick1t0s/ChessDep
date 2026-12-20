import { h, clear } from './dom.js';
import { initLayout } from './layout.js';
import { toast } from './toast.js';

const me = await initLayout({ auth: 'required', active: 'admin' });

const main = h('main', { class: 'wrap-wide admin' });
document.body.appendChild(main);

if (me && me.role !== 'admin') {
  main.append(h('p', {}, 'Нет доступа'));
} else {
  const TABS = [
    { key: 'catalog', label: 'Наборы', path: './admin/catalog.js', fn: 'mount' },
    { key: 'cases', label: 'Кейсы', path: './admin/cases.js', fn: 'mount' },
    { key: 'users', label: 'Пользователи', path: './admin/users.js', fn: 'mount' },
    { key: 'settings', label: 'Настройки', path: './admin/settings.js', fn: 'mount' },
    { key: 'market', label: 'Маркет', path: './admin/misc.js', fn: 'mountMarket' },
    { key: 'audit', label: 'Журнал', path: './admin/misc.js', fn: 'mountAudit' },
  ];

  main.append(h('h1', { class: 'page-title' }, 'Админка'));

  const buttons = new Map();
  const tabsRow = h('div', { class: 'admin-tabs' });
  for (const t of TABS) {
    const btn = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, t.label);
    btn.addEventListener('click', () => openTab(t.key));
    buttons.set(t.key, btn);
    tabsRow.appendChild(btn);
  }
  const container = h('div', { class: 'admin-tab' });
  main.append(tabsRow, container);

  let current = null;
  let tabSeq = 0;

  function resolveTabKey(hash) {
    const raw = (hash || '').replace(/^#/, '');
    return TABS.some((t) => t.key === raw) ? raw : 'catalog';
  }

  async function openTab(key, { updateHash = true } = {}) {
    const validKey = TABS.some((t) => t.key === key) ? key : 'catalog';
    if (current === validKey) return;
    current = validKey;
    const seq = ++tabSeq;
    const tab = TABS.find((t) => t.key === validKey);
    for (const [k, btn] of buttons) {
      btn.className = k === validKey ? 'btn btn-gold btn-sm' : 'btn btn-ghost btn-sm';
    }
    const sub = h('div');
    clear(container);
    container.appendChild(sub);
    if (updateHash && location.hash.slice(1) !== validKey) {
      location.hash = validKey;
    }
    try {
      const mod = await import(tab.path);
      if (seq !== tabSeq) return;
      await mod[tab.fn](sub);
    } catch (e) {
      if (seq === tabSeq) {
        current = null;
        toast(e.message, 'error');
      }
    }
  }

  window.addEventListener('hashchange', () => {
    openTab(resolveTabKey(location.hash), { updateHash: false });
  });

  openTab(resolveTabKey(location.hash));
}
