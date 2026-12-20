import { api } from './api.js';
import { h, clear } from './dom.js';
import { initLayout, setBalance } from './layout.js';
import { toast } from './toast.js';
import { confirmModal } from './modal.js';
import { fmtCrystals, PIECE_NAME_RU } from './format.js';
import { itemCard, invItemCard, RARITIES, RARITY_RU } from './items.js';

const me = await initLayout({ auth: 'optional', active: 'market' });

const main = h('main', { class: 'wrap-wide market' });
document.body.appendChild(main);

main.appendChild(h('h1', { class: 'page-title' }, 'Маркет'));

const tabs = h('div', { class: 'mk-tabs' });
const feedTab = h('button', { type: 'button', class: 'btn btn-gold' }, 'Лоты');
tabs.appendChild(feedTab);
let mineTab = null;
if (me !== null) {
  mineTab = h('button', { type: 'button', class: 'btn btn-ghost' }, 'Мои лоты');
  tabs.appendChild(mineTab);
  const historyLink = h('a', { href: '/trade-history.html', class: 'btn btn-ghost' }, 'История сделок');
  tabs.appendChild(historyLink);
}
main.appendChild(tabs);

function mkSelect(options) {
  const sel = h('select');
  for (const [value, label] of options) {
    sel.appendChild(h('option', { value }, label));
  }
  return sel;
}

const kindSel = mkSelect([['', 'Все'], ['piece', 'Фигуры'], ['board', 'Доски'], ['case', 'Кейсы']]);
const raritySel = mkSelect([['', 'Все'], ...RARITIES.map((r) => [r, RARITY_RU[r]])]);
const sideSel = mkSelect([['', 'Все'], ['w', 'Белые'], ['b', 'Чёрные']]);
const pieceSel = mkSelect([['', 'Все'], ...['P', 'N', 'B', 'R', 'Q', 'K'].map((p) => [p, PIECE_NAME_RU[p]])]);
const sortSel = mkSelect([['new', 'Новые'], ['price_asc', 'Сначала дешёвые'], ['price_desc', 'Сначала дорогие']]);

const totalLine = h('p', { class: 'mk-total' });
const feedGrid = h('div', { class: 'item-grid' });
const pager = h('div', { class: 'mk-pager' });
const feedView = h('div', {},
  h('div', { class: 'mk-filters' }, kindSel, raritySel, sideSel, pieceSel, sortSel),
  totalLine,
  feedGrid,
  pager,
);

const mineSel = mkSelect([['active', 'Активные'], ['sold', 'Проданные'], ['cancelled', 'Снятые']]);
const mineGrid = h('div', { class: 'item-grid' });
const mineEmpty = h('p', {}, 'Нет лотов');
const mineView = h('div', {},
  h('div', { class: 'mk-filters' }, mineSel),
  mineGrid,
  mineEmpty,
);

main.appendChild(feedView);
main.appendChild(mineView);

for (const sel of [kindSel, raritySel, sideSel, pieceSel, sortSel]) {
  sel.addEventListener('change', () => {
    page = 1;
    loadFeed();
  });
}
mineSel.addEventListener('change', loadMine);

feedTab.addEventListener('click', () => setView('feed'));
if (mineTab !== null) mineTab.addEventListener('click', () => setView('mine'));

let mode = 'feed';
let page = 1;
let total = 0;
let feedSeq = 0;
let mineSeq = 0;
let feedLoading = false;
let buyBusy = false;
const purchasedListingIds = new Set();

setView('feed');

async function loadFeed() {
  const seq = ++feedSeq;
  feedLoading = true;
  renderPager();
  const params = new URLSearchParams();
  params.set('page', String(page));
  params.set('limit', '20');
  params.set('sort', sortSel.value);
  if (kindSel.value) params.set('kind', kindSel.value);
  if (raritySel.value) params.set('rarity', raritySel.value);
  if (sideSel.value) params.set('side', sideSel.value);
  if (pieceSel.value) params.set('piece_type', pieceSel.value);
  try {
    const out = await api('GET', '/market?' + params.toString());
    if (seq !== feedSeq) return true;
    total = out.total;
    const pages = Math.max(1, Math.ceil(total / 20));
    if (page > pages) {
      page = pages;
      return loadFeed();
    }
    totalLine.textContent = 'Найдено: ' + String(total);
    clear(feedGrid);
    for (const l of out.items) {
      feedGrid.appendChild(lotCard(l));
    }
    return true;
  } catch (e) {
    if (seq === feedSeq) toast(e.message, 'error');
    return false;
  } finally {
    if (seq === feedSeq) {
      feedLoading = false;
      renderPager();
    }
  }
}

function lotCard(l) {
  const row = h('div', { class: 'mk-row' },
    h('span', { class: 'mk-price mono' }, fmtCrystals(l.price)),
    h('span', { class: 'mk-seller' }, l.seller_login),
  );
  if (me !== null && !l.mine) {
    const sold = purchasedListingIds.has(l.id);
    const buyBtn = h('button', { type: 'button', class: 'btn btn-gold btn-sm', disabled: sold }, sold ? 'Куплено' : 'Купить');
    buyBtn.addEventListener('click', () => buyListing(l, buyBtn));
    row.appendChild(buyBtn);
  }
  if (l.item.kind === 'case') {
    row.appendChild(h('a', { class: 'btn btn-ghost btn-sm', href: '/market-item.html?case=' + String(l.item.case.id) }, 'История'));
    return invItemCard(l.item, {
      badge: l.mine ? 'Ваш лот' : undefined,
      extra: row,
    });
  }
  row.appendChild(h('a', { class: 'btn btn-ghost btn-sm', href: '/market-item.html?def=' + String(l.item.def.id) }, 'История'));
  return itemCard(l.item.def, {
    exterior: l.item.exterior,
    image: l.item.image,
    badge: l.mine ? 'Ваш лот' : undefined,
    extra: row,
  });
}

function renderPager() {
  clear(pager);
  const pages = Math.max(1, Math.ceil(total / 20));
  const prev = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', disabled: feedLoading || page <= 1 }, 'Назад');
  const next = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', disabled: feedLoading || page >= pages }, 'Вперёд');
  prev.addEventListener('click', () => {
    if (feedLoading || page <= 1) return;
    page -= 1;
    loadFeed();
  });
  next.addEventListener('click', () => {
    if (feedLoading || page >= pages) return;
    page += 1;
    loadFeed();
  });
  pager.append(prev, h('span', {}, String(page) + ' / ' + String(pages)), next);
}

async function buyListing(l, btn) {
  if (buyBusy || purchasedListingIds.has(l.id) || (btn && btn.disabled)) return;
  buyBusy = true;
  if (btn) btn.disabled = true;
  let purchased = false;
  try {
    const name = l.item.kind === 'case' ? l.item.case.name : l.item.def.name;
    const ok = await confirmModal('Покупка', name + ' за ' + fmtCrystals(l.price), 'Купить', 'gold');
    if (!ok) return;
    try {
      await api('POST', '/market/listings/' + String(l.id) + '/buy');
    } catch (e) {
      toast(e.message, 'error');
      return;
    }
    purchased = true;
    purchasedListingIds.add(l.id);
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Куплено';
    }
    toast('Куплено', 'success');

    try {
      const fresh = await api('GET', '/me');
      setBalance(fresh.balance);
    } catch {
      toast('Покупка выполнена, но не удалось обновить баланс', 'info');
    }

    const refreshed = await loadFeed();
    if (!refreshed) {
      toast('Покупка выполнена, но не удалось обновить список лотов', 'info');
    }
  } finally {
    buyBusy = false;
    if (btn && !purchased && !purchasedListingIds.has(l.id)) btn.disabled = false;
  }
}

async function loadMine() {
  const seq = ++mineSeq;
  mineEmpty.hidden = true;
  try {
    const listings = await api('GET', '/me/listings?status=' + encodeURIComponent(mineSel.value));
    if (seq !== mineSeq) return;
    clear(mineGrid);
    for (const l of listings) {
      mineGrid.appendChild(myLotCard(l));
    }
    mineEmpty.hidden = listings.length > 0;
  } catch (e) {
    if (seq === mineSeq) toast(e.message, 'error');
  }
}

function myLotCard(l) {
  const row = h('div', { class: 'mk-row' },
    h('span', { class: 'mk-price mono' }, fmtCrystals(l.price)),
    h('span', { class: 'mk-seller' }, new Date(l.created_at).toLocaleString('ru-RU')),
  );
  if (l.status === 'active') {
    const cancelBtn = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, 'Снять');
    cancelBtn.addEventListener('click', () => cancelListing(l, cancelBtn));
    row.appendChild(cancelBtn);
  }
  if (l.item.kind === 'case') {
    return invItemCard(l.item, { extra: row });
  }
  return itemCard(l.item.def, {
    exterior: l.item.exterior,
    image: l.item.image,
    extra: row,
  });
}

async function cancelListing(l, btn) {
  if (btn && btn.disabled) return;
  if (btn) btn.disabled = true;
  try {
    await api('DELETE', '/market/listings/' + String(l.id));
    toast('Лот снят', 'info');
    await loadMine();
  } catch (e) {
    toast(e.message, 'error');
    if (btn) btn.disabled = false;
  }
}

function setView(next) {
  mode = next;
  feedView.hidden = next !== 'feed';
  mineView.hidden = next !== 'mine';
  feedTab.className = 'btn ' + (next === 'feed' ? 'btn-gold' : 'btn-ghost');
  if (mineTab !== null) mineTab.className = 'btn ' + (next === 'mine' ? 'btn-gold' : 'btn-ghost');
  if (next === 'feed') loadFeed();
  else loadMine();
}
