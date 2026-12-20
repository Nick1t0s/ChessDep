import { api } from './api.js';
import { h, clear } from './dom.js';
import { toast } from './toast.js';

const STATUS_TEXT = {
  accepted: 'Принято',
  declined: 'Отклонено',
  cancelled: 'Отменено',
  expired: 'Истекло',
  unavailable: 'Недоступно',
  pending: 'Ожидает ответа',
};

const busyNotificationIds = new Set();

function stopAllPropagation(e) {
  e.stopPropagation();
}

export function createNotificationActions(item, { onUpdate, getUnreadCount } = {}) {
  const container = h('div', { class: 'notif-actions' });
  container.addEventListener('click', stopAllPropagation);
  container.addEventListener('pointerdown', stopAllPropagation);
  container.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') e.stopPropagation();
  });

  renderInto(container, item, onUpdate, getUnreadCount);
  return container;
}

function renderInto(container, item, onUpdate, getUnreadCount) {
  clear(container);
  if (!item) return;

  const allowed = Array.isArray(item.allowed_actions) ? item.allowed_actions : [];
  const state = item.action_state || null;
  const gameId = item.game_id || (item.data && item.data.game_id) || null;

  if (allowed.length > 0) {
    const btnsRow = h('div', { class: 'notif-action-buttons' });

    if (allowed.includes('accept')) {
      const acceptBtn = h(
        'button',
        {
          type: 'button',
          class: 'btn btn-gold btn-sm notif-action-btn notif-action-accept',
        },
        'Принять',
      );
      acceptBtn.addEventListener('pointerdown', stopAllPropagation);
      acceptBtn.addEventListener('click', (e) => {
        stopAllPropagation(e);
        e.preventDefault();
        handleAction(container, item, 'accept', onUpdate, getUnreadCount);
      });
      btnsRow.appendChild(acceptBtn);
    }

    if (allowed.includes('decline')) {
      const declineBtn = h(
        'button',
        {
          type: 'button',
          class: 'btn btn-ghost btn-sm notif-action-btn notif-action-decline',
        },
        'Отклонить',
      );
      declineBtn.addEventListener('pointerdown', stopAllPropagation);
      declineBtn.addEventListener('click', (e) => {
        stopAllPropagation(e);
        e.preventDefault();
        handleAction(container, item, 'decline', onUpdate, getUnreadCount);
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

async function handleAction(container, item, action, onUpdate, getUnreadCount) {
  if (busyNotificationIds.has(item.id)) return;
  busyNotificationIds.add(item.id);

  const btns = container.querySelectorAll('button');
  for (const b of btns) b.disabled = true;

  try {
    const wasUnread = !item.read;
    const res = await api('POST', `/notifications/${item.id}/action`, { action });
    const finalStatus = (res && res.status) || (action === 'accept' ? 'accepted' : 'declined');
    const finalGameId = (res && res.game_id) || item.game_id || (item.data && item.data.game_id) || null;
    item.action_state = finalStatus;
    item.allowed_actions = [];
    item.read = true;
    if (finalGameId) {
      item.game_id = finalGameId;
    }

    let nextCount;
    if (typeof res?.unread_count === 'number') {
      nextCount = Math.max(0, res.unread_count);
    } else if (typeof getUnreadCount === 'function') {
      const base = Math.max(0, Number(getUnreadCount()) || 0);
      nextCount = wasUnread ? Math.max(0, base - 1) : base;
    }

    const detail = {
      itemId: item.id,
      read: true,
      action_state: finalStatus,
      allowed_actions: [],
      game_id: finalGameId,
    };
    if (typeof nextCount === 'number') {
      detail.count = nextCount;
    }

    if (typeof onUpdate === 'function') {
      onUpdate(res, item, { wasUnread, nextCount });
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
    renderInto(container, item, onUpdate, getUnreadCount);
  } catch (err) {
    toast((err && err.message) || 'Ошибка обработки действия', 'error');
    for (const b of btns) b.disabled = false;
  } finally {
    busyNotificationIds.delete(item.id);
  }
}
