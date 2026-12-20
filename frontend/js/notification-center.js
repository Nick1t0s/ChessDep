import { api } from './api.js';
import { h, clear } from './dom.js';
import { toast } from './toast.js';
import { playSound } from './sound.js';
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

let pollTimer = null;
let inFlight = false;
let pendingRepoll = false;
let pollSeq = 0;
let pollingActive = false;
let baselineInitialized = false;
const seenIds = new Set();
let latestItems = [];
let currentUnreadCount = 0;
let lastFetchError = false;

let badgeEl = null;
let bellBtn = null;
let popoverEl = null;
let listEl = null;
let markAllBtn = null;

const KIND_ICONS = {
  friend_request: '👤',
  friend_accepted: '🤝',
  match_invite: '♟',
  market_sale: '◈',
  gift: '🎁',
};

export function isSafeHref(url) {
  if (typeof url !== 'string') return false;
  if (/[\x00-\x1f\x7f]/.test(url)) return false;
  if (url.startsWith('//') || url.includes('\\')) return false;
  return url.startsWith('/') || url.startsWith('#');
}

export function setupNotificationCenter() {
  const container = h('div', { class: 'notif-center' });

  bellBtn = h(
    'button',
    {
      type: 'button',
      class: 'notif-bell-btn',
      title: 'Уведомления',
      'aria-label': 'Уведомления',
      'aria-haspopup': 'dialog',
      'aria-expanded': 'false',
    },
    h('span', { class: 'notif-bell-icon', 'aria-hidden': 'true' }, '🔔'),
  );

  badgeEl = h('span', { class: 'notif-badge', hidden: true });
  bellBtn.appendChild(badgeEl);

  popoverEl = h(
    'div',
    {
      class: 'notif-popover',
      role: 'dialog',
      'aria-label': 'Панель уведомлений',
      hidden: true,
    },
  );

  const popoverHead = h(
    'div',
    { class: 'notif-popover-head' },
    h('span', { class: 'notif-popover-title' }, 'Уведомления'),
  );

  markAllBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-ghost btn-sm notif-read-all-btn',
      title: 'Прочитать все',
      disabled: true,
    },
    'Прочитать все',
  );
  markAllBtn.addEventListener('click', onMarkAllRead);
  popoverHead.appendChild(markAllBtn);

  listEl = h('div', { class: 'notif-popover-list' });

  const popoverFoot = h(
    'div',
    { class: 'notif-popover-foot' },
    h('a', { href: '/notifications.html', class: 'notif-all-link' }, 'Все уведомления →'),
  );

  popoverEl.append(popoverHead, listEl, popoverFoot);
  container.append(bellBtn, popoverEl);

  bellBtn.addEventListener('click', togglePopover);

  document.addEventListener('click', onDocumentClick);
  document.addEventListener('keydown', onDocumentKeydown);
  window.addEventListener('chessdep:notifications-updated', onExternalSync);
  window.addEventListener('chessdep:notifications-busy', onExternalBusy);
  window.addEventListener('chessdep:notifications-read-all-busy', onExternalReadAllBusy);

  startPolling();

  return container;
}

function applyItemPatch(list, detail) {
  if (detail.itemId === undefined) return false;
  const found = list.find((it) => it.id === detail.itemId);
  if (!found) return false;
  if (detail.read === true) found.read = true;
  if (detail.action_state !== undefined) found.action_state = detail.action_state;
  if (Array.isArray(detail.allowed_actions)) found.allowed_actions = [...detail.allowed_actions];
  if (detail.game_id !== undefined && detail.game_id !== null) found.game_id = detail.game_id;
  return true;
}

function onExternalReadAllBusy(ev) {
  if (!markAllBtn) return;
  const busy = Boolean(ev?.detail?.busy);
  markAllBtn.disabled = busy || currentUnreadCount === 0;
}

function onExternalBusy(ev) {
  const { itemId, busy } = ev?.detail || {};
  if (itemId === undefined || !popoverEl) return;
  const btns = popoverEl.querySelectorAll(
    `.notif-actions[data-notif-id="${CSS.escape(String(itemId))}"] button`
  );
  for (const b of btns) b.disabled = Boolean(busy) || b.getAttribute('data-stale-disabled') === 'true';
}

function onExternalSync(ev) {
  ++pollSeq;
  const detail = ev?.detail || {};
  const hasActionPatch = detail.action_state !== undefined || Array.isArray(detail.allowed_actions);
  if (typeof detail.count === 'number') {
    if (detail.rev === undefined || detail.rev >= getMutationRev()) {
      updateBadge(detail.count);
    } else {
      updateBadge(getUnreadCount());
    }
    if (detail.readAll === true || detail.count === 0) {
      for (const item of latestItems) item.read = true;
    }
    applyItemPatch(latestItems, detail);
    if (popoverEl && !popoverEl.hasAttribute('hidden')) {
      renderPopoverList();
    }
    return;
  }
  if (detail.itemId !== undefined) {
    applyItemPatch(latestItems, detail);
    if (popoverEl && !popoverEl.hasAttribute('hidden')) {
      renderPopoverList();
    }
    if (!hasActionPatch) pollNotifications();
    return;
  }
  pollNotifications();
}

function togglePopover(ev) {
  if (ev) ev.stopPropagation();
  const willOpen = popoverEl.hasAttribute('hidden');
  if (willOpen) {
    popoverEl.removeAttribute('hidden');
    bellBtn.setAttribute('aria-expanded', 'true');
    renderPopoverList();
    pollNotifications().then(() => {
      focusFirstControl();
    });
    focusFirstControl();
  } else {
    closePopover(true);
  }
}

function focusFirstControl() {
  if (popoverEl.hasAttribute('hidden')) return;
  if (markAllBtn && !markAllBtn.disabled) {
    markAllBtn.focus();
    return;
  }
  const firstItem = popoverEl.querySelector('.notif-item, .notif-all-link, button:not(:disabled)');
  if (firstItem && typeof firstItem.focus === 'function') {
    firstItem.focus();
  }
}

function closePopover(returnFocus = false) {
  if (!popoverEl.hasAttribute('hidden')) {
    popoverEl.setAttribute('hidden', 'hidden');
    bellBtn.setAttribute('aria-expanded', 'false');
    if (returnFocus && bellBtn) {
      bellBtn.focus();
    }
  }
}

function onDocumentClick(ev) {
  if (!popoverEl.hasAttribute('hidden')) {
    if (!popoverEl.contains(ev.target) && !bellBtn.contains(ev.target)) {
      closePopover(false);
    }
  }
}

function onDocumentKeydown(ev) {
  if (ev.key === 'Escape' && !popoverEl.hasAttribute('hidden')) {
    closePopover(true);
  }
}

export function updateBadge(count) {
  currentUnreadCount = Math.max(0, Number(count) || 0);
  if (badgeEl) {
    if (currentUnreadCount > 0) {
      badgeEl.removeAttribute('hidden');
      badgeEl.textContent = currentUnreadCount > 99 ? '99+' : String(currentUnreadCount);
      badgeEl.setAttribute('aria-label', `${currentUnreadCount} непрочитанных`);
      bellBtn.setAttribute('aria-label', `Уведомления (${currentUnreadCount} непрочитанных)`);
      if (markAllBtn && !isReadAllBusy()) markAllBtn.disabled = false;
    } else {
      badgeEl.setAttribute('hidden', 'hidden');
      badgeEl.textContent = '0';
      badgeEl.removeAttribute('aria-label');
      bellBtn.setAttribute('aria-label', 'Уведомления');
      if (markAllBtn && !isReadAllBusy()) markAllBtn.disabled = true;
    }
  }
}

export function renderPopoverList() {
  if (!listEl) return;
  clear(listEl);

  if (lastFetchError && latestItems.length === 0) {
    const errBox = h(
      'div',
      { class: 'notif-empty social-error' },
      h('p', null, 'Ошибка загрузки уведомлений'),
    );
    const retryBtn = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, 'Повторить');
    retryBtn.addEventListener('click', () => {
      clear(listEl);
      listEl.appendChild(h('div', { class: 'notif-empty' }, 'Загрузка...'));
      pollNotifications();
    });
    errBox.appendChild(retryBtn);
    listEl.appendChild(errBox);
    return;
  }

  if (!baselineInitialized && inFlight) {
    listEl.appendChild(h('div', { class: 'notif-empty' }, 'Загрузка...'));
    return;
  }

  if (!latestItems || latestItems.length === 0) {
    listEl.appendChild(h('div', { class: 'notif-empty' }, 'Нет новых уведомлений'));
    return;
  }

  for (const item of latestItems.slice(0, 6)) {
    const icon = KIND_ICONS[item.kind] || '🔔';
    const rowClasses = ['notif-item'];
    if (!item.read) rowClasses.push('unread');

    const contentBox = h(
      'div',
      { class: 'notif-content' },
      h('div', { class: 'notif-title' }, item.title || 'Уведомление'),
      item.body ? h('div', { class: 'notif-body' }, item.body) : null,
      h('div', { class: 'notif-date' }, formatDate(item.created_at)),
    );

    // Action controls (accept/decline/status)
    const actionControls = createNotificationActions(item, {
      onUpdate: () => {
        ++pollSeq;
      },
    });
    contentBox.appendChild(actionControls);

    const itemEl = h(
      'div',
      { class: rowClasses.join(' '), role: 'button', tabindex: '0', 'data-notif-id': String(item.id) },
      h('span', { class: 'notif-kind-icon', 'aria-hidden': 'true' }, icon),
      contentBox,
    );

    const onActivate = async (e) => {
      if (isNotificationBusy(item.id)) return;
      if (e && e.target && e.target.closest('.notif-actions')) {
        return;
      }

      const gameId = item.game_id || (item.data && item.data.game_id) || null;
      let targetHref = item.href;
      if (item.kind === 'match_invite' && item.action_state === 'accepted' && gameId) {
        targetHref = `/game.html?id=${encodeURIComponent(gameId)}`;
      } else if (item.kind === 'friend_request' && (!targetHref || !isSafeHref(targetHref))) {
        targetHref = '/friends.html';
      }

      if (!item.read) {
        registerNotificationItem(item);
        setNotificationBusy(item.id, 'read', true);
        try {
          await api('POST', `/notifications/${item.id}/read`);
          ++pollSeq;
          const detail = commitNotificationRead(item);
          item.read = true;
          updateBadge(detail.count);
          itemEl.classList.remove('unread');
          window.dispatchEvent(
            new CustomEvent('chessdep:notifications-updated', { detail }),
          );
        } catch (err) {
          toast((err && err.message) || 'Не удалось отметить уведомление', 'error');
          return;
        } finally {
          setNotificationBusy(item.id, 'read', false);
        }
      }
      const deadInvite = item.kind === 'match_invite'
        && !gameId
        && ['declined', 'expired', 'cancelled', 'unavailable'].includes(item.action_state);
      closePopover(true);
      if (!deadInvite && isSafeHref(targetHref)) {
        location.href = targetHref;
      }
    };

    itemEl.addEventListener('click', onActivate);
    itemEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        onActivate(e);
      }
    });

    listEl.appendChild(itemEl);
  }
}

async function onMarkAllRead() {
  if (isReadAllBusy() || currentUnreadCount === 0) return;
  setReadAllBusy(true);
  if (markAllBtn) markAllBtn.disabled = true;

  try {
    await api('POST', '/notifications/read-all');
    ++pollSeq;
    const detail = commitNotificationReadAll(latestItems.map((it) => it.id));
    for (const item of latestItems) {
      item.read = true;
    }
    updateBadge(0);
    renderPopoverList();
    toast('Все уведомления прочитаны', 'success');
    window.dispatchEvent(
      new CustomEvent('chessdep:notifications-updated', { detail }),
    );
  } catch (err) {
    toast((err && err.message) || 'Не удалось прочитать уведомления', 'error');
  } finally {
    setReadAllBusy(false);
    updateBadge(getUnreadCount());
  }
}

export async function pollNotifications({ skipIfInFlight = false } = {}) {
  if (document.visibilityState !== 'visible') return;
  if (inFlight) {
    if (!skipIfInFlight) pendingRepoll = true;
    return;
  }

  const seq = ++pollSeq;
  const startRev = getMutationRev();
  inFlight = true;
  try {
    const res = await api('GET', '/notifications?limit=10', undefined, { redirectOn401: false });
    if (!res || seq !== pollSeq || startRev !== getMutationRev()) return;

    lastFetchError = false;
    const rawItems = res.items || [];
    const items = rawItems.map((it) => mergeServerItem(it, startRev));
    const count = typeof res.unread_count === 'number' ? res.unread_count : items.filter((x) => !x.read).length;
    syncUnreadFromServer(count, startRev);

    if (!baselineInitialized) {
      for (const it of items) {
        seenIds.add(it.id);
      }
      baselineInitialized = true;
    } else {
      const incomingNew = [];
      for (const it of items) {
        if (!seenIds.has(it.id)) {
          seenIds.add(it.id);
          if (!it.read) {
            incomingNew.push(it);
          }
        }
      }
      let hasMarketSale = false;
      let hasGift = false;
      for (let i = incomingNew.length - 1; i >= 0; i--) {
        const n = incomingNew[i];
        const msg = n.title && n.body ? `${n.title}: ${n.body}` : n.title || n.body || 'Новое уведомление';
        toast(msg, n.kind === 'market_sale' ? 'success' : 'info');
        if (n.kind === 'market_sale') {
          hasMarketSale = true;
          try {
            playSound('sale');
          } catch {
            /* ignore audio issues */
          }
        } else if (n.kind === 'gift') {
          hasGift = true;
        }
      }
      if (hasMarketSale) {
        window.dispatchEvent(new CustomEvent('chessdep:market-sale'));
      }
      if (hasGift) {
        window.dispatchEvent(new CustomEvent('chessdep:gift-received'));
      }
    }

    latestItems = items;
    updateBadge(getUnreadCount());
    window.dispatchEvent(new CustomEvent('chessdep:notifications-polled', {
      detail: { items: items.map((it) => applyLocalOverrides(it)), count: getUnreadCount(), rev: getMutationRev() },
    }));
    if (popoverEl && !popoverEl.hasAttribute('hidden')) {
      renderPopoverList();
    }
  } catch (err) {
    if (seq !== pollSeq) return;
    if (err && err.status === 401) {
      stopPolling();
    } else {
      lastFetchError = true;
      if (popoverEl && !popoverEl.hasAttribute('hidden')) {
        renderPopoverList();
      }
    }
  } finally {
    inFlight = false;
    if (pendingRepoll && pollingActive && document.visibilityState === 'visible') {
      pendingRepoll = false;
      pollNotifications();
    }
  }
}

export function startPolling() {
  if (pollTimer !== null) return;
  pollingActive = true;

  pollNotifications();

  if (pollTimer !== null) return;
  pollTimer = setInterval(() => {
    if (document.visibilityState === 'visible') {
      pollNotifications();
    }
  }, 10000);

  window.addEventListener('focus', onFocusRefresh);
  document.addEventListener('visibilitychange', onVisibilityChange);
  window.addEventListener('pagehide', stopPolling);
}

window.addEventListener('pageshow', (e) => {
  if (e && e.persisted && bellBtn) {
    window.addEventListener('chessdep:notifications-updated', onExternalSync);
    window.addEventListener('chessdep:notifications-busy', onExternalBusy);
    window.addEventListener('chessdep:notifications-read-all-busy', onExternalReadAllBusy);
    startPolling();
  }
});

function onFocusRefresh() {
  if (document.visibilityState === 'visible') {
    pollNotifications({ skipIfInFlight: true });
  }
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible') {
    pollNotifications({ skipIfInFlight: true });
  }
}

export function stopPolling() {
  pollingActive = false;
  pendingRepoll = false;
  ++pollSeq;
  if (pollTimer !== null) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  window.removeEventListener('focus', onFocusRefresh);
  document.removeEventListener('visibilitychange', onVisibilityChange);
  window.removeEventListener('pagehide', stopPolling);
  window.removeEventListener('chessdep:notifications-updated', onExternalSync);
  window.removeEventListener('chessdep:notifications-busy', onExternalBusy);
  window.removeEventListener('chessdep:notifications-read-all-busy', onExternalReadAllBusy);
}

function formatDate(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '';
  const now = new Date();
  const diffSec = Math.floor((now.getTime() - d.getTime()) / 1000);
  if (diffSec < 60) return 'только что';
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} мин назад`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} ч назад`;
  return d.toLocaleDateString('ru-RU', { day: 'numeric', month: 'short' });
}
