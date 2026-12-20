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
    for (const b of btns) b.disabled = false;
  } finally {
    setNotificationBusy(item.id, 'action', false);
  }
}
