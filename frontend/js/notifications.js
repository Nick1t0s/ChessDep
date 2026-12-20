import { api } from './api.js';
import { h, clear } from './dom.js';
import { initLayout } from './layout.js';
import { toast } from './toast.js';
import { createNotificationActions } from './notification-actions.js';
import {
  applyLocalOverrides,
  commitNotificationRead,
  commitNotificationReadAll,
  getMutationRev,
  getUnreadCount,
  isNotificationBusy,
  isReadAllBusy,
  mergeServerItem,
  registerNotificationItem,
  setNotificationBusy,
  setReadAllBusy,
  syncUnreadFromServer,
} from './notification-state.js';

await initLayout({ auth: 'required', active: '' });

const main = h('main', { class: 'wrap-wide social-page notif-page' });
document.body.appendChild(main);

// Header
const header = h('div', { class: 'page-header notif-header' });
const titleRow = h(
  'div',
  { class: 'notif-header-title' },
  h('h1', { class: 'page-title' }, 'Уведомления'),
);

const unreadBadge = h('span', { class: 'pill notif-header-badge', hidden: true });
titleRow.appendChild(unreadBadge);

const markAllBtn = h(
  'button',
  {
    type: 'button',
    class: 'btn btn-ghost btn-sm notif-mark-all-btn',
    disabled: true,
  },
  'Прочитать все',
);
markAllBtn.addEventListener('click', onMarkAllRead);

header.append(titleRow, markAllBtn);
main.appendChild(header);

// Notification list container
const listContainer = h('div', { class: 'notif-list' });
const emptyState = h(
  'div',
  { class: 'social-empty card', hidden: true },
  h('p', { class: 'social-empty-title' }, 'Уведомлений нет'),
  h(
    'p',
    { class: 'social-empty-sub' },
    'Здесь будут появляться приглашения в игру, заявки в друзья и новости маркета.',
  ),
);
const loadingState = h('div', { class: 'social-loading' }, 'Загрузка уведомлений...');
const loadMoreBtn = h(
  'button',
  {
    type: 'button',
    class: 'btn btn-ghost btn-sm notif-load-more',
    hidden: true,
  },
  'Загрузить ещё',
);
loadMoreBtn.addEventListener('click', onLoadMore);

main.append(emptyState, loadingState, listContainer, loadMoreBtn);

// State
let items = [];
let nextCursor = null;
let unreadCount = 0;
let initialLoading = false;
let loadingMore = false;

const KIND_INFO = {
  friend_request: { icon: '👤', label: 'Заявка в друзья' },
  friend_accepted: { icon: '🤝', label: 'Дружба' },
  match_invite: { icon: '♟', label: 'Вызов на партию' },
  market_sale: { icon: '◈', label: 'Маркет' },
  gift: { icon: '🎁', label: 'Подарок' },
};

function isSafeHref(url) {
  if (typeof url !== 'string') return false;
  if (/[\x00-\x1f\x7f]/.test(url)) return false;
  if (url.startsWith('//') || url.includes('\\')) return false;
  return url.startsWith('/') || url.startsWith('#');
}

let initialLoadFailed = false;

async function loadInitial() {
  initialLoading = true;
  initialLoadFailed = false;
  loadingState.removeAttribute('hidden');
  emptyState.setAttribute('hidden', 'hidden');
  loadMoreBtn.setAttribute('hidden', 'hidden');
  clear(listContainer);
  items = [];
  nextCursor = null;

  const startRev = getMutationRev();
  try {
    const res = await api('GET', '/notifications?limit=20');
    const rawItems = (res && res.items) || [];
    items = rawItems.map((it) => mergeServerItem(it, startRev));
    nextCursor = (res && res.next_cursor) || null;
    const serverCount =
      typeof res?.unread_count === 'number'
        ? res.unread_count
        : items.filter((x) => !x.read).length;
    if (syncUnreadFromServer(serverCount, startRev)) {
      unreadCount = serverCount;
      window.dispatchEvent(
        new CustomEvent('chessdep:notifications-updated', {
          detail: { count: unreadCount, rev: getMutationRev() },
        }),
      );
    } else {
      unreadCount = getUnreadCount();
    }

    renderList();
  } catch (err) {
    initialLoadFailed = true;
    toast((err && err.message) || 'Ошибка загрузки уведомлений', 'error');
    clear(listContainer);
    const errBox = h(
      'div',
      { class: 'social-empty card social-error' },
      h('p', { class: 'social-empty-title' }, 'Не удалось загрузить уведомления'),
    );
    const retryBtn = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, 'Повторить');
    retryBtn.addEventListener('click', () => loadInitial());
    errBox.appendChild(retryBtn);
    listContainer.appendChild(errBox);
  } finally {
    initialLoading = false;
    loadingState.setAttribute('hidden', 'hidden');
  }
}

async function onLoadMore() {
  if (initialLoading || loadingMore || !nextCursor) return;
  loadingMore = true;
  loadMoreBtn.disabled = true;

  const startRev = getMutationRev();
  try {
    const res = await api(
      'GET',
      `/notifications?before_id=${encodeURIComponent(nextCursor)}&limit=20`,
    );
    const rawNew = (res && res.items) || [];
    nextCursor = (res && res.next_cursor) || null;
    if (typeof res?.unread_count === 'number') {
      if (syncUnreadFromServer(res.unread_count, startRev)) {
        unreadCount = res.unread_count;
      } else {
        unreadCount = getUnreadCount();
      }
    }

    const existingIds = new Set(items.map((x) => x.id));
    for (const raw of rawNew) {
      const merged = mergeServerItem(raw, startRev);
      if (!existingIds.has(merged.id)) {
        existingIds.add(merged.id);
        items.push(merged);
        listContainer.appendChild(renderNotificationItem(merged));
      }
    }

    updateHeaderState();
  } catch (err) {
    toast((err && err.message) || 'Ошибка загрузки следующей страницы', 'error');
  } finally {
    loadingMore = false;
    loadMoreBtn.disabled = false;
    updateHeaderState();
  }
}

function updateHeaderState() {
  if (unreadCount > 0) {
    unreadBadge.removeAttribute('hidden');
    unreadBadge.textContent = `${unreadCount} новых`;
    if (!isReadAllBusy()) markAllBtn.disabled = false;
  } else {
    unreadBadge.setAttribute('hidden', 'hidden');
    markAllBtn.disabled = true;
  }

  if (nextCursor) {
    loadMoreBtn.removeAttribute('hidden');
  } else {
    loadMoreBtn.setAttribute('hidden', 'hidden');
  }
}

function renderList() {
  clear(listContainer);

  if (items.length === 0) {
    emptyState.removeAttribute('hidden');
    updateHeaderState();
    return;
  }

  emptyState.setAttribute('hidden', 'hidden');

  for (const it of items) {
    listContainer.appendChild(renderNotificationItem(it));
  }

  updateHeaderState();
}

function renderNotificationItem(item) {
  const kindMeta = KIND_INFO[item.kind] || { icon: '🔔', label: 'Уведомление' };
  const cardClasses = ['card', 'notif-card'];
  if (!item.read) cardClasses.push('unread');

  const card = h('div', { class: cardClasses.join(' '), 'data-notif-id': String(item.id) });

  // Icon
  const iconEl = h('div', { class: 'notif-card-icon', 'aria-hidden': 'true' }, kindMeta.icon);

  // Content
  const content = h('div', { class: 'notif-card-content' });

  const topRow = h('div', { class: 'notif-card-top' });
  topRow.appendChild(h('span', { class: 'notif-card-kind' }, kindMeta.label));
  topRow.appendChild(h('time', { class: 'notif-card-date' }, formatDateTime(item.created_at)));
  content.appendChild(topRow);

  if (item.title) {
    content.appendChild(h('h3', { class: 'notif-card-title' }, item.title));
  }

  if (item.body) {
    content.appendChild(h('p', { class: 'notif-card-body' }, item.body));
  }

  // Actions row
  const actions = h('div', { class: 'notif-card-actions' });

  // Actionable notification buttons (accept/decline/status/open game)
  const actionControls = createNotificationActions(item);
  actions.appendChild(actionControls);

  const allowed = Array.isArray(item.allowed_actions) ? item.allowed_actions : [];
  const gameId = item.game_id || (item.data && item.data.game_id) || null;

  // Review fix 4: Accepted notification game_id shows game link rather than original stale invite href
  let targetHref = item.href;
  if (item.action_state === 'accepted' && gameId) {
    targetHref = `/game.html?id=${encodeURIComponent(gameId)}`;
  } else if (item.kind === 'friend_request' && (!targetHref || !isSafeHref(targetHref))) {
    targetHref = '/friends.html';
  }

  // Show "Перейти" only if safe href exists and not already showing action buttons, open game link, or dead invite
  const isDeadInvite = item.kind === 'match_invite'
    && !gameId
    && ['declined', 'expired', 'cancelled', 'unavailable'].includes(item.action_state);
  const hasDedicatedActionBtn = allowed.length > 0 || (item.action_state === 'accepted' && gameId);
  if (isSafeHref(targetHref) && !hasDedicatedActionBtn && !isDeadInvite) {
    actions.appendChild(
      h(
        'a',
        {
          class: 'btn btn-gold btn-sm',
          href: targetHref,
        },
        'Перейти',
      ),
    );
  }

  if (!item.read) {
    const markBtn = h('button', {
      type: 'button',
      class: 'btn btn-ghost btn-sm notif-mark-read-btn',
      disabled: isNotificationBusy(item.id),
    }, 'Прочитать');
    markBtn.addEventListener('click', async () => {
      if (isNotificationBusy(item.id)) return;
      registerNotificationItem(item);
      setNotificationBusy(item.id, 'read', true);
      markBtn.disabled = true;

      try {
        await api('POST', `/notifications/${item.id}/read`);
        const detail = commitNotificationRead(item);
        item.read = true;
        unreadCount = detail.count;
        card.className = 'card notif-card';
        markBtn.remove();
        updateHeaderState();
        window.dispatchEvent(
          new CustomEvent('chessdep:notifications-updated', { detail }),
        );
      } catch (err) {
        toast((err && err.message) || 'Ошибка обновления статуса', 'error');
        markBtn.disabled = false;
      } finally {
        setNotificationBusy(item.id, 'read', false);
      }
    });
    actions.appendChild(markBtn);
  }

  if (actions.children.length > 0) {
    content.appendChild(actions);
  }

  card.append(iconEl, content);
  return card;
}

async function onMarkAllRead() {
  if (isReadAllBusy() || unreadCount === 0) return;
  setReadAllBusy(true);
  markAllBtn.disabled = true;

  try {
    await api('POST', '/notifications/read-all');
    const detail = commitNotificationReadAll(items.map((it) => it.id));
    for (const it of items) {
      it.read = true;
    }
    unreadCount = 0;
    renderList();
    toast('Все уведомления прочитаны', 'success');
    window.dispatchEvent(
      new CustomEvent('chessdep:notifications-updated', { detail }),
    );
  } catch (err) {
    toast((err && err.message) || 'Ошибка отметки всех прочитанными', 'error');
  } finally {
    setReadAllBusy(false);
    unreadCount = getUnreadCount();
    updateHeaderState();
  }
}

async function refreshUnreadStateQuietly() {
  if (initialLoading) return;
  const startRev = getMutationRev();
  try {
    const res = await api('GET', '/notifications/unread-count', undefined, { redirectOn401: false });
    if (res && typeof res.count === 'number' && syncUnreadFromServer(res.count, startRev)) {
      unreadCount = res.count;
      updateHeaderState();
    }
  } catch {
    /* ignore */
  }
}

function replaceCardInDom(item) {
  if (!listContainer || !item) return;
  const existing = listContainer.querySelector(
    `.notif-card[data-notif-id="${CSS.escape(String(item.id))}"]`
  );
  if (existing) {
    existing.replaceWith(renderNotificationItem(item));
  }
}

function onReadAllBusy(event) {
  const busy = Boolean(event?.detail?.busy);
  markAllBtn.disabled = busy || unreadCount === 0;
}

function onNotificationBusy(event) {
  const { itemId, busy } = event?.detail || {};
  if (itemId === undefined || !listContainer) return;
  const cards = listContainer.querySelectorAll(
    `.notif-card[data-notif-id="${CSS.escape(String(itemId))}"]`
  );
  for (const card of cards) {
    const btns = card.querySelectorAll('button');
    for (const b of btns) b.disabled = Boolean(busy) || b.getAttribute('data-stale-disabled') === 'true';
  }
}

function onFocusRefresh() {
  if (document.visibilityState === 'visible') {
    refreshUnreadStateQuietly();
  }
}

function onNotificationsUpdated(event) {
  const detail = event?.detail || {};
  if (detail.readAll) {
    for (const it of items) it.read = true;
    unreadCount = getUnreadCount();
    if (!initialLoading) renderList();
    else updateHeaderState();
    return;
  }
  if (detail.itemId !== undefined) {
    const found = items.find((it) => it.id === detail.itemId);
    if (found) {
      if (detail.read) found.read = true;
      if (detail.action_state !== undefined) found.action_state = detail.action_state;
      if (Array.isArray(detail.allowed_actions)) found.allowed_actions = [...detail.allowed_actions];
      if (detail.game_id !== undefined && detail.game_id !== null) found.game_id = detail.game_id;
    }
    if (typeof detail.count === 'number') {
      unreadCount = detail.rev !== undefined && detail.rev < getMutationRev()
        ? getUnreadCount()
        : detail.count;
    }
    if (!initialLoading) {
      if (found) replaceCardInDom(found);
      updateHeaderState();
    } else {
      updateHeaderState();
    }
    return;
  }
  if (isReadAllBusy()) return;
  if (typeof detail.count === 'number') {
    unreadCount = detail.rev !== undefined && detail.rev < getMutationRev()
      ? getUnreadCount()
      : detail.count;
    updateHeaderState();
  }
}

function itemSignature(item) {
  const allowed = Array.isArray(item.allowed_actions) ? item.allowed_actions.join(',') : '';
  const gameId = item.game_id || (item.data && item.data.game_id) || '';
  return JSON.stringify([
    item.id,
    Boolean(item.read),
    item.kind || '',
    item.title || '',
    item.body || '',
    item.href || '',
    item.created_at || '',
    item.action_state || '',
    allowed,
    gameId,
  ]);
}

function patchListInPlace(nextItems, prevSignatures) {
  if (!listContainer) return;
  if (nextItems.length === 0) {
    clear(listContainer);
    emptyState.removeAttribute('hidden');
    updateHeaderState();
    return;
  }

  emptyState.setAttribute('hidden', 'hidden');

  const existingNodes = new Map();
  for (const child of Array.from(listContainer.children)) {
    const idAttr = child.getAttribute('data-notif-id');
    if (idAttr !== null) existingNodes.set(idAttr, child);
  }

  const desiredNodes = [];
  for (const it of nextItems) {
    const idStr = String(it.id);
    const existing = existingNodes.get(idStr);
    const nextSig = itemSignature(it);
    if (existing && prevSignatures.get(it.id) === nextSig) {
      existingNodes.delete(idStr);
      desiredNodes.push(existing);
    } else {
      const freshNode = renderNotificationItem(it);
      if (existing) {
        existing.replaceWith(freshNode);
        existingNodes.delete(idStr);
      }
      desiredNodes.push(freshNode);
    }
  }

  for (const stale of existingNodes.values()) {
    stale.remove();
  }

  for (let i = 0; i < desiredNodes.length; i += 1) {
    const node = desiredNodes[i];
    if (listContainer.children[i] !== node) {
      listContainer.insertBefore(node, listContainer.children[i] || null);
    }
  }

  updateHeaderState();
}

function onNotificationsPolled(event) {
  if (initialLoading || loadingMore || isReadAllBusy() || initialLoadFailed) return;
  if (event.detail?.rev !== undefined && event.detail.rev !== getMutationRev()) return;
  const prevSignatures = new Map(items.map((item) => [item.id, itemSignature(item)]));
  const fresh = (event.detail.items || []).map((it) => applyLocalOverrides(it));
  const byId = new Map(items.map((item) => [item.id, applyLocalOverrides(item)]));
  for (const item of fresh) {
    if (!isNotificationBusy(item.id)) {
      byId.set(item.id, item);
    }
  }
  const nextItems = [...byId.values()].sort((a, b) => b.id - a.id);
  items = nextItems;
  unreadCount = getUnreadCount();
  patchListInPlace(nextItems, prevSignatures);
}

let syncBound = false;
function bindPageSync() {
  if (syncBound) return;
  syncBound = true;
  window.addEventListener('focus', onFocusRefresh);
  document.addEventListener('visibilitychange', onFocusRefresh);
  window.addEventListener('pagehide', onPageCleanup);
  window.addEventListener('chessdep:notifications-polled', onNotificationsPolled);
  window.addEventListener('chessdep:notifications-updated', onNotificationsUpdated);
  window.addEventListener('chessdep:notifications-busy', onNotificationBusy);
  window.addEventListener('chessdep:notifications-read-all-busy', onReadAllBusy);
}

function onPageCleanup() {
  if (!syncBound) return;
  syncBound = false;
  window.removeEventListener('focus', onFocusRefresh);
  document.removeEventListener('visibilitychange', onFocusRefresh);
  window.removeEventListener('pagehide', onPageCleanup);
  window.removeEventListener('chessdep:notifications-polled', onNotificationsPolled);
  window.removeEventListener('chessdep:notifications-updated', onNotificationsUpdated);
  window.removeEventListener('chessdep:notifications-busy', onNotificationBusy);
  window.removeEventListener('chessdep:notifications-read-all-busy', onReadAllBusy);
}

window.addEventListener('pageshow', (e) => {
  if (e && e.persisted) {
    bindPageSync();
    refreshUnreadStateQuietly();
  }
});
bindPageSync();

function formatDateTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '';
  return d.toLocaleString('ru-RU', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

loadInitial();
