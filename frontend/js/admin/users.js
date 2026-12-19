// Админка — вкладка «Пользователи»: поиск, карточка, бан, баланс, выдача предмета.
import { api } from '../api.js';
import { h, clear } from '../dom.js';
import { toast } from '../toast.js';
import { openModal } from '../modal.js';
import { fmtCrystals } from '../format.js';
import { RARITY_RU, CASE_KIND_RU } from '../items.js';

let viewSeq = 0;

export async function mount(root) {
  clear(root);
  root.append(
    h('h1', { class: 'page-title' }, 'Пользователи'),
  );
  const tab = h('div', { class: 'admin-section' });
  root.appendChild(tab);
  await renderList(tab);
}

// ---------- список ----------

async function renderList(host) {
  ++viewSeq;
  clear(host);

  const q = h('input', { type: 'text', placeholder: 'логин или email', autocomplete: 'off' });
  const searchBtn = h('button', { type: 'button', class: 'btn btn-gold' }, 'Найти');
  const found = h('p', { class: 'admin-muted' }, 'Найдено: …');
  const tableView = h('div', { class: 'admin-section' });
  const pager = h('div', { class: 'admin-row' });

  const openDetail = (id) => renderDetail(host, id);

  const limit = 50;
  let page = 1;
  let total = 0;
  let loading = false;
  let searchSeq = 0;

  const renderPager = () => {
    clear(pager);
    const pages = Math.max(1, Math.ceil(total / limit));
    if (pages <= 1) return;
    const prev = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', disabled: loading || page <= 1 }, 'Назад');
    const next = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', disabled: loading || page >= pages }, 'Вперёд');
    prev.addEventListener('click', () => {
      if (loading || page <= 1) return;
      page -= 1;
      load();
    });
    next.addEventListener('click', () => {
      if (loading || page >= pages) return;
      page += 1;
      load();
    });
    pager.append(prev, h('span', {}, String(page) + ' / ' + String(pages)), next);
  };

  const load = async () => {
    const seq = ++searchSeq;
    const term = q.value.trim();
    let path = '/admin/users?page=' + String(page) + '&limit=' + String(limit);
    if (term) path += '&q=' + encodeURIComponent(term);
    loading = true;
    searchBtn.disabled = true;
    renderPager();
    try {
      const out = await api('GET', path);
      if (seq !== searchSeq) return;
      total = Number(out.total ?? 0);
      clear(found);
      found.append('Найдено: ' + total);
      clear(tableView);
      tableView.appendChild(usersTable(out.items ?? [], openDetail));
    } catch (e) {
      if (seq === searchSeq) toast(e.message, 'error');
    } finally {
      if (seq === searchSeq) {
        loading = false;
        searchBtn.disabled = false;
        renderPager();
      }
    }
  };

  const search = () => {
    page = 1;
    return load();
  };

  searchBtn.addEventListener('click', search);
  q.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !searchBtn.disabled) search();
  });

  host.append(
    h('div', { class: 'admin-row' }, q, searchBtn),
    found,
    tableView,
    pager,
  );
  await search();
}

function usersTable(items, openDetail) {
  const tbody = h('tbody');
  for (const u of items) {
    const open = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, 'Открыть');
    open.addEventListener('click', () => openDetail(u.id));
    tbody.appendChild(h('tr', {},
      h('td', { class: 'mono' }, String(u.id)),
      h('td', {}, u.login),
      h('td', {}, u.email ?? ''),
      h('td', {}, u.role),
      h('td', {}, u.is_banned ? 'Да' : ''),
      h('td', { class: 'mono' }, fmtCrystals(u.balance)),
      h('td', {}, String(u.elo)),
      h('td', {}, new Date(u.created_at).toLocaleString('ru-RU')),
      h('td', {}, open),
    ));
  }
  return h('table', { class: 'admin-table' },
    h('thead', {}, h('tr', {},
      h('th', {}, 'ID'),
      h('th', {}, 'Логин'),
      h('th', {}, 'Email'),
      h('th', {}, 'Роль'),
      h('th', {}, 'Бан'),
      h('th', {}, 'Баланс'),
      h('th', {}, 'Elo'),
      h('th', {}, 'Создан'),
      h('th', {}, ''),
    )),
    tbody,
  );
}

// ---------- карточка ----------

async function renderDetail(host, id) {
  const seq = ++viewSeq;
  let u = null;
  try {
    u = await api('GET', '/admin/users/' + encodeURIComponent(id));
  } catch (e) {
    if (seq !== viewSeq) return;
    toast(e.message, 'error');
    await renderList(host);
    return;
  }
  if (seq !== viewSeq) return;
  clear(host);

  const refresh = () => renderDetail(host, id);

  const back = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, '← К списку');
  back.addEventListener('click', () => renderList(host));

  const actions = h('div', { class: 'admin-row' });
  if (u.is_banned) {
    const unbanBtn = h('button', { type: 'button', class: 'btn btn-ghost' }, 'Разбанить');
    unbanBtn.addEventListener('click', async () => {
      unbanBtn.disabled = true;
      try {
        await api('POST', '/admin/users/' + id + '/unban');
        toast('Пользователь разбанен', 'success');
        refresh();
      } catch (e) {
        toast(e.message, 'error');
        unbanBtn.disabled = false;
      }
    });
    actions.appendChild(unbanBtn);
  } else {
    const banBtn = h('button', { type: 'button', class: 'btn btn-danger' }, 'Забанить');
    banBtn.addEventListener('click', () => openBanModal(u, refresh));
    actions.appendChild(banBtn);
  }

  const balanceBtn = h('button', { type: 'button', class: 'btn btn-gold' }, 'Изменить баланс');
  balanceBtn.addEventListener('click', () => openBalanceModal(u, refresh));
  actions.appendChild(balanceBtn);

  const grantBtn = h('button', { type: 'button', class: 'btn btn-ghost' }, 'Выдать предмет');
  grantBtn.addEventListener('click', () => openGrantModal(u, refresh, grantBtn));
  actions.appendChild(grantBtn);

  host.append(
    back,
    h('div', { class: 'card' },
      h('h2', { class: 'card-title' }, u.login),
      h('p', {}, 'Email: ' + (u.email ?? '—')),
      h('p', {}, 'Роль: ' + u.role),
      h('p', {}, 'Бан: ' + (u.is_banned ? 'Да' : 'Нет')),
      h('p', {}, 'Баланс: ' + fmtCrystals(u.balance)),
      h('p', {}, 'Elo: ' + String(u.elo)),
      h('p', {}, 'Скинов: ' + String(u.items_owned)),
      h('p', {}, 'Активных лотов: ' + String(u.active_listings)),
      h('p', {}, 'Активная партия: ' + (u.active_game_id == null ? '—' : String(u.active_game_id))),
    ),
    actions,
    h('div', { class: 'admin-section' },
      h('h3', { class: 'card-title' }, 'Операции'),
      ledgerTable(u.ledger ?? []),
    ),
  );
}

// ---------- операции ----------

function ledgerTable(rows) {
  const tbody = h('tbody');
  for (const r of rows) {
    tbody.appendChild(h('tr', {},
      h('td', {}, new Date(r.created_at).toLocaleString('ru-RU')),
      h('td', {}, r.reason),
      h('td', { class: 'mono' }, fmtDelta(r.delta)),
      h('td', { class: 'mono' }, fmtCrystals(r.balance_after)),
      h('td', { class: 'mono' }, r.ref == null ? '—' : String(r.ref)),
    ));
  }
  return h('table', { class: 'admin-table' },
    h('thead', {}, h('tr', {},
      h('th', {}, 'Дата'),
      h('th', {}, 'Причина'),
      h('th', {}, 'Сумма'),
      h('th', {}, 'Баланс после'),
      h('th', {}, 'Ref'),
    )),
    tbody,
  );
}

function fmtDelta(delta) {
  const n = Number(delta);
  return (n > 0 ? '+' : '') + fmtCrystals(n);
}

// ---------- модалки ----------

function openBanModal(u, refresh) {
  const expectedSeq = viewSeq;
  const reason = h('textarea', { id: 'adm-ban-reason', rows: 4, maxlength: 200, placeholder: 'Причина бана' });
  const body = h('div', { class: 'admin-form' },
    h('div', { class: 'field' },
      h('label', { for: 'adm-ban-reason' }, 'Причина (1–200 символов)'),
      reason,
    ),
  );
  openModal({
    title: 'Забанить: ' + u.login,
    titleAnim: 'none',
    body,
    actions: [
      { label: 'Отмена', kind: 'ghost' },
      { label: 'Забанить', kind: 'danger', onClick: async () => {
        const reasonText = reason.value.trim();
        if (reasonText.length === 0 || reasonText.length > 200) {
          toast('Укажите причину (1–200 символов)', 'error');
          return false;
        }
        try {
          await api('POST', '/admin/users/' + u.id + '/ban', { reason: reasonText });
          toast('Пользователь забанен', 'success');
          if (viewSeq === expectedSeq) refresh();
          return true;
        } catch (e) {
          toast(e.message, 'error');
          return false;
        }
      } },
    ],
  });
}

function openBalanceModal(u, refresh) {
  const expectedSeq = viewSeq;
  const delta = h('input', { id: 'adm-balance-delta', type: 'number', step: 1, autocomplete: 'off' });
  const comment = h('input', { id: 'adm-balance-comment', type: 'text', maxlength: 200, autocomplete: 'off' });
  const body = h('div', { class: 'admin-form' },
    h('div', { class: 'field' },
      h('label', { for: 'adm-balance-delta' }, 'Изменение (целое, ≠ 0, может быть отрицательным)'),
      delta,
    ),
    h('div', { class: 'field' },
      h('label', { for: 'adm-balance-comment' }, 'Комментарий (1–200 символов)'),
      comment,
    ),
  );
  openModal({
    title: 'Изменить баланс: ' + u.login,
    titleAnim: 'none',
    body,
    actions: [
      { label: 'Отмена', kind: 'ghost' },
      { label: 'Сохранить', kind: 'gold', onClick: async () => {
        const raw = delta.value.trim();
        const num = Number(raw);
        if (raw === '' || !Number.isInteger(num) || num === 0) {
          toast('Введите целое изменение, не 0', 'error');
          return false;
        }
        const commentText = comment.value.trim();
        if (commentText.length === 0 || commentText.length > 200) {
          toast('Укажите комментарий (1–200 символов)', 'error');
          return false;
        }
        try {
          await api('POST', '/admin/users/' + u.id + '/balance', { delta: num, comment: commentText });
          toast('Баланс изменён', 'success');
          if (viewSeq === expectedSeq) refresh();
          return true;
        } catch (e) {
          toast(e.message, 'error');
          return false;
        }
      } },
    ],
  });
}

async function openGrantModal(u, refresh, triggerBtn) {
  if (triggerBtn && triggerBtn.disabled) return;
  const expectedSeq = viewSeq;
  if (triggerBtn) triggerBtn.disabled = true;
  let defs = [];
  let cases = [];
  let sets = [];
  try {
    [defs, cases, sets] = await Promise.all([
      api('GET', '/item-defs'),
      api('GET', '/admin/cases'),
      api('GET', '/admin/sets'),
    ]);
  } catch (e) {
    toast(e.message, 'error');
    return;
  } finally {
    if (triggerBtn) triggerBtn.disabled = false;
  }
  if (viewSeq !== expectedSeq) return;
  const releasedSetCodes = new Set(
    (Array.isArray(sets) ? sets : []).filter((s) => s.status === 'released').map((s) => s.code),
  );
  defs = (Array.isArray(defs) ? defs : []).filter((d) => d.set && releasedSetCodes.has(d.set.code));
  cases = (Array.isArray(cases) ? cases : []).filter((c) => c.status !== 'draft');
  if (defs.length === 0 && cases.length === 0) {
    toast('Нет скинов и кейсов для выдачи', 'info');
    return;
  }

  const kindSel = h('select', { id: 'adm-grant-kind' });
  if (defs.length > 0) kindSel.appendChild(h('option', { value: 'skin' }, 'Скин'));
  if (cases.length > 0) kindSel.appendChild(h('option', { value: 'case' }, 'Кейс'));

  const itemSel = h('select', { id: 'adm-grant-item' });
  const itemLabel = h('label', { for: 'adm-grant-item' }, 'Скин');
  const fillItems = () => {
    clear(itemSel);
    if (kindSel.value === 'skin') {
      for (const def of defs) {
        itemSel.appendChild(h('option', { value: String(def.id) },
          def.name + ' · ' + (RARITY_RU[def.rarity] ?? def.rarity)));
      }
    } else {
      for (const c of cases) {
        itemSel.appendChild(h('option', { value: String(c.id) },
          c.name + ' · ' + (CASE_KIND_RU[c.kind] ?? c.kind)));
      }
    }
    itemLabel.textContent = kindSel.value === 'skin' ? 'Скин' : 'Кейс';
  };
  fillItems();
  kindSel.addEventListener('change', fillItems);

  const body = h('div', { class: 'admin-form' },
    h('div', { class: 'field' },
      h('label', { for: 'adm-grant-kind' }, 'Что выдать'),
      kindSel,
    ),
    h('div', { class: 'field' },
      itemLabel,
      itemSel,
    ),
  );
  openModal({
    title: 'Выдать предмет: ' + u.login,
    titleAnim: 'none',
    body,
    actions: [
      { label: 'Отмена', kind: 'ghost' },
      { label: 'Выдать', kind: 'gold', onClick: async () => {
        const itemId = Number(itemSel.value);
        if (!Number.isInteger(itemId)) {
          toast('Выберите предмет', 'error');
          return false;
        }
        const payload = kindSel.value === 'skin'
          ? { item_def_id: itemId }
          : { case_id: itemId };
        try {
          await api('POST', '/admin/users/' + u.id + '/grant-item', payload);
          toast('Предмет выдан', 'success');
          if (viewSeq === expectedSeq) refresh();
          return true;
        } catch (e) {
          toast(e.message, 'error');
          return false;
        }
      } },
    ],
  });
}
