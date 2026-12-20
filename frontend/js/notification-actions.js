import { api } from './api.js';
import { h, clear } from './dom.js';
import { toast } from './toast.js';
import {
  commitNotificationAction,
  isNotificationBusy,
  registerNotificationItem,
  setNotificationBusy,
} from './notification-state.js';

const STATUS_TEXT = {
  accepted: 'Принято',
  declined: 'Отклонено',
  cancelled: 'Отменено',
  expired: 'Истекло',
  unavailable: 'Недоступно',
  pending: 'Ожидает ответа',
};

function stopAllPropagation(e) {
  e.stopPropagation();
}

export function createNotificationActions(item, { onUpdate } = {}) {
  const container = h('div', { class: 'notif-actions', 'data-notif-id': item ? String(item.id) : '' });
  container.addEventListener('click', stopAllPropagation);
  container.addEventListener('pointerdown', stopAllPropagation);
  container.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') e.stopPropagation();
  });

  if (item) registerNotificationItem(item);
  renderInto(container, item, onUpdate);
  return container;
}

function renderInto(container, item, onUpdate) {
  clear(container);
  if (!item) return;

  const allowed = Array.isArray(item.allowed_actions) ? item.allowed_actions : [];
  const state = item.action_state || null;
  const gameId = item.game_id || (item.data && item.data.game_id) || null;
  const busy = isNotificationBusy(item.id);

  if (allowed.length > 0) {
    const btnsRow = h('div', { class: 'notif-action-buttons' });

    if (allowed.includes('accept')) {
      const acceptBtn = h(
        'button',
        {
          type: 'button',
          class: 'btn btn-gold btn-sm notif-action-btn notif-action-accept',
          disabled: busy,
        },
        'Принять',
      );
      acceptBtn.addEventListener('pointerdown', stopAllPropagation);
      acceptBtn.addEventListener('click', (e) => {
        stopAllPropagation(e);
        e.preventDefault();
        handleAction(container, item, 'accept', onUpdate);
      });
      btnsRow.appendChild(acceptBtn);
    }

    if (allowed.includes('decline')) {
      const declineBtn = h(
        'button',
        {
          type: 'button',
          class: 'btn btn-ghost btn-sm notif-action-btn notif-action-decline',
          disabled: busy,
        },
        'Отклонить',
      );
      declineBtn.addEventListener('pointerdown', stopAllPropagation);
      declineBtn.addEventListener('click', (e) => {
        stopAllPropagation(e);
        e.preventDefault();
        handleAction(container, item, 'decline', onUpdate);
      });
      btnsRow.appendChild(declineBtn);
    }

    container.appendChild(btnsRow);
    return;
  }

  if (state && state !== 'pending') {
    const label = STATUS_TEXT[state] || state;
    const statusEl = h(
      'span',
      { class: 'pill notif-action-status notif-status-' + state },
      label,
    );
    container.appendChild(statusEl);

    // If accepted and game_id exists, offer direct button to open the game
    if (state === 'accepted' && gameId) {
      const openGameLink = h(
        'a',
        {
          class: 'btn btn-gold btn-sm notif-action-btn notif-game-link',
          href: `/game.html?id=${encodeURIComponent(gameId)}`,
        },
        'Открыть партию',
      );
      openGameLink.addEventListener('pointerdown', stopAllPropagation);
      openGameLink.addEventListener('click', stopAllPropagation);
      container.appendChild(openGameLink);
    }
  }
}

const STALE_ACTION_ERROR_CODES = new Set([
  'ACTION_NOT_ALLOWED',
  'INVITE_NOT_FOUND',
  'INVITE_EXPIRED',
  'INVITE_DECLINED',
  'INVITE_ALREADY_HANDLED',
  'INVALID_INVITE',
  'REQUEST_NOT_FOUND',
  'ALREADY_FRIENDS',
  'USER_BANNED',
  'CONTACT_BLOCKED',
  'FORBIDDEN',
  'NOTIFICATION_NOT_FOUND',
]);

async function refreshSingleNotification(item) {
  const beforeId = Number(item.id) + 1;
  if (!Number.isSafeInteger(beforeId) || beforeId < 1) return null;
  const res = await api(
    'GET',
    `/notifications?before_id=${encodeURIComponent(beforeId)}&limit=1`,
    undefined,
    { redirectOn401: false },
  );
  const found = (res && Array.isArray(res.items))
    ? res.items.find((it) => it && it.id === item.id) || null
    : null;
  return { found, unread_count: res?.unread_count };
}

async function handleAction(container, item, action, onUpdate) {
  if (isNotificationBusy(item.id)) return;
  registerNotificationItem(item);
  setNotificationBusy(item.id, 'action', true);

  const btns = container.querySelectorAll('button');
  for (const b of btns) b.disabled = true;

  try {
    const res = await api('POST', `/notifications/${item.id}/action`, { action });
    const finalStatus = (res && res.status) || (action === 'accept' ? 'accepted' : 'declined');
    const finalGameId = (res && res.game_id) || item.game_id || (item.data && item.data.game_id) || null;
    const serverCount = typeof res?.unread_count === 'number' ? res.unread_count : undefined;
    const detail = commitNotificationAction(item, {
      action_state: finalStatus,
      allowed_actions: [],
      game_id: finalGameId,
      serverCount,
    });
    item.action_state = detail.action_state;
    item.allowed_actions = [];
    item.read = true;
    if (detail.game_id) {
      item.game_id = detail.game_id;
    }

    if (typeof onUpdate === 'function') {
      onUpdate(res, item, { wasUnread: detail.transitionedToRead, nextCount: detail.count });
    }
    window.dispatchEvent(new CustomEvent('chessdep:notifications-updated', { detail }));

    if (action === 'accept' && res && res.game_id) {
      location.href = `/game.html?id=${encodeURIComponent(res.game_id)}`;
      return;
    }

    const isFriendReq = item.kind === 'friend_request';
    const msg = action === 'accept'
      ? (isFriendReq ? 'Заявка в друзья принята' : 'Приглашение принято')
      : (isFriendReq ? 'Заявка в друзья отклонена' : 'Приглашение отклонено');
    toast(msg, 'info');
    renderInto(container, item, onUpdate);
  } catch (err) {
    toast((err && err.message) || 'Ошибка обработки действия', 'error');
    if (err && STALE_ACTION_ERROR_CODES.has(err.code)) {
      try {
        const refreshed = await refreshSingleNotification(item);
        const fresh = refreshed?.found || null;
        if (fresh) {
          item.read = Boolean(fresh.read);
          item.action_state = fresh.action_state ?? null;
          item.allowed_actions = Array.isArray(fresh.allowed_actions) ? [...fresh.allowed_actions] : [];
          item.game_id = fresh.game_id ?? null;
          let detail;
          if (fresh.read) {
            detail = commitNotificationAction(fresh, {
              action_state: item.action_state,
              allowed_actions: item.allowed_actions,
              game_id: item.game_id,
              serverCount: typeof refreshed.unread_count === 'number' ? refreshed.unread_count : undefined,
            });
          } else {
            registerNotificationItem(fresh);
            detail = {
              itemId: fresh.id,
              read: false,
              action_state: item.action_state,
              allowed_actions: [...item.allowed_actions],
              game_id: item.game_id,
              count: typeof refreshed.unread_count === 'number' ? refreshed.unread_count : undefined,
            };
          }
          if (typeof onUpdate === 'function') {
            onUpdate(null, item, { wasUnread: false, nextCount: detail.count });
          }
          window.dispatchEvent(new CustomEvent('chessdep:notifications-updated', { detail }));
          renderInto(container, item, onUpdate);
        } else {
          for (const b of btns) b.setAttribute('data-stale-disabled', 'true');
        }
      } catch {
        // Не выдумываем окончательный статус при ошибке обновления; кнопки оставляем заблокированными.
        for (const b of btns) b.setAttribute('data-stale-disabled', 'true');
      }
      return;
    }
    for (const b of btns) b.disabled = false;
  } finally {
    setNotificationBusy(item.id, 'action', false);
  }
}
